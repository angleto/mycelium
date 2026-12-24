"""Taxonomy service: unified tags + typed client/project profiles
(docs/adr/0003). RBAC, optimistic concurrency, i18n, audit.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.attachment_store import get_attachment_store
from mycelium_core.concurrency import optimistic_update
from mycelium_core.config import get_settings
from mycelium_core.errors import DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.attachment import Attachment
from mycelium_core.models.client_profile import ClientProfile
from mycelium_core.models.invoice import Invoice
from mycelium_core.models.membership import Role
from mycelium_core.models.memory_blob import MemoryBlob, MemoryBlobTag
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.organization import Organization
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.tag import TAG_ACTIVE, Tag, TagKind
from mycelium_core.models.tag_scope import TagScope
from mycelium_core.models.task import Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.sdi_code import is_valid_sdi_code, normalize_sdi_code
from mycelium_core.services import audit, economics, note_lineage
from mycelium_core.services.date_format import validate_date_format
from mycelium_core.services.rbac import require_role
from mycelium_core.tax_code import is_valid_tax_code, normalize_tax_code, tax_code_country
from mycelium_core.vat import is_valid_vat_code, normalize_vat


def _checked_tax_code(
    code: str | None, *, country: str | None, country_code: str | None
) -> str | None:
    """The one place a client's codice fiscale is admitted: normalized, and
    refused when it cannot be one. Every write path of ``client_profile`` goes
    through here, the connector's gap-filling door included, so a placeholder
    like ``0`` can no longer reach the record and fail later as an XSD error
    on a document built from it. A foreign counterpart is judged by the XSD
    facet only (see ``mycelium_core.tax_code``)."""
    normalized = normalize_tax_code(code)
    if not is_valid_tax_code(normalized, tax_code_country(country, country_code)):
        raise DomainError(MessageCode.INVOICE_INVALID, detail=f"client tax_code '{normalized}'")
    return normalized


def _checked_sdi_code(code: str | None) -> str | None:
    """The one place a client's codice destinatario is admitted: normalized,
    and refused when the schema facet cannot accept it. A refusal rather than a
    repair: an over-long code has no correct shorter form, and truncating one
    names a different recipient."""
    normalized = normalize_sdi_code(code)
    if not is_valid_sdi_code(normalized):
        raise DomainError(MessageCode.INVOICE_INVALID, detail=f"client sdi_code '{normalized}'")
    return normalized


@dataclass(frozen=True, slots=True)
class ClientInput:
    legal_name: str
    first_name: str | None = None
    last_name: str | None = None
    country_code: str | None = None
    vat_number: str | None = None
    tax_code: str | None = None
    address: str | None = None
    civic_number: str | None = None
    postal_code: str | None = None
    city: str | None = None
    province: str | None = None
    country: str | None = None
    sdi_code: str | None = None
    pec: str | None = None
    invoice_series: str | None = None
    payment_iban: str | None = None
    description: str | None = None
    default_billable: bool = True
    hourly_rate: Decimal | None = None
    agent_hourly_rate: Decimal | None = None
    currency: str = "EUR"
    timezone: str | None = None
    default_payment_conditions_code: str | None = None
    default_payment_method_code: str | None = None
    default_payment_terms_days: int | None = None
    invoice_language: str | None = None
    invoice_date_format: str | None = None


# Tag kinds any member may create/rename (free-form facets): the
# generic label and the memory channel. Client/project carry typed
# satellite profiles and stay owner/admin-gated.
_MEMBER_TAG_KINDS: frozenset[TagKind] = frozenset({TagKind.generic, TagKind.memory_channel})

# Kinds that only exist together with their satellite profile row, so
# they are never creatable through the plain tag door (docs/adr/0003).
_PROFILED_TAG_KINDS: frozenset[TagKind] = frozenset({TagKind.client, TagKind.project})

# ProjectProfile columns a generic field patch may write. ``client_tag_id``
# (structural) and ``workflow_id`` (own versioned door) are excluded on
# purpose -- see ``update_project``.
_PROJECT_PATCHABLE_FIELDS: frozenset[str] = frozenset({"budget", "description"})


async def _insert_tag(
    session: AsyncSession,
    org_id: uuid.UUID,
    kind: TagKind,
    name: str,
    color: str | None,
) -> Tag:
    tag = Tag(org_id=org_id, kind=kind, name=name, color=color)
    try:
        async with session.begin_nested():
            session.add(tag)
            await session.flush()
    except IntegrityError as exc:
        raise DomainError(MessageCode.TAG_DUPLICATE) from exc
    return tag


async def create_tag(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    kind: TagKind,
    name: str,
    color: str | None = None,
) -> Tag:
    """Create a free-form tag (kind ``generic``).

    ``client`` and ``project`` are refused here, a deliberate breaking
    change: this door inserts a bare ``tags`` row and NO satellite
    profile, so a project born here has no
    ``project_profile.client_tag_id`` -- invariant (d) violated by
    construction, and every project->client lookup on it (task
    creation, tag_assignment) resolves to None. ``create_client`` /
    ``create_project`` are the only doors, because they are the only
    ones that also write the profile row (docs/adr/0003)."""
    if kind is TagKind.memory_channel:
        # Channels are a controlled, seeded vocabulary managed by the
        # platform admin via /memory/channels, never created ad-hoc from
        # arbitrary user input through the generic tag endpoint: an
        # integration needs a deterministic, well-known target, not a
        # free-form tag (docs/adr/0005, FR-8).
        raise DomainError(MessageCode.CHANNEL_NOT_TAG_CREATABLE)
    if kind in _PROFILED_TAG_KINDS:
        raise DomainError(MessageCode.TAG_KIND_NOT_CREATABLE)
    minimum = Role.member if kind in _MEMBER_TAG_KINDS else Role.admin
    await require_role(session, org_id, actor_id, minimum)
    tag = await _insert_tag(session, org_id, kind, name, color)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag.id,
        action="create",
    )
    return tag


def _new_client_profile(
    tag_id: uuid.UUID,
    org_id: uuid.UUID,
    profile: ClientInput,
    country_code: str | None,
    vat_number: str | None,
    tax_code: str | None,
) -> ClientProfile:
    """Map a ``ClientInput`` (+ normalized VAT and tax code) to a ``ClientProfile`` row.
    Shared by ``create_client`` and ``resolve_or_create_client`` so the two
    paths never drift on which fields are persisted."""
    return ClientProfile(
        tag_id=tag_id,
        org_id=org_id,
        legal_name=profile.legal_name,
        first_name=profile.first_name,
        last_name=profile.last_name,
        country_code=country_code,
        vat_number=vat_number,
        tax_code=tax_code,
        address=profile.address,
        civic_number=profile.civic_number,
        postal_code=profile.postal_code,
        city=profile.city,
        province=profile.province,
        country=profile.country,
        sdi_code=_checked_sdi_code(profile.sdi_code),
        pec=profile.pec,
        invoice_series=profile.invoice_series,
        payment_iban=profile.payment_iban,
        description=profile.description,
        default_billable=profile.default_billable,
        hourly_rate=profile.hourly_rate,
        agent_hourly_rate=profile.agent_hourly_rate,
        currency=profile.currency,
        timezone=profile.timezone,
        default_payment_conditions_code=profile.default_payment_conditions_code,
        default_payment_method_code=profile.default_payment_method_code,
        default_payment_terms_days=profile.default_payment_terms_days,
        invoice_language=profile.invoice_language,
        invoice_date_format=validate_date_format(profile.invoice_date_format),
    )


async def create_client(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    profile: ClientInput,
) -> Tag:
    # First, before anything is read: an economic input is the owner's to
    # write, with the same refusal whatever the target (docs/adr/0109).
    await economics.grant_to_write(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="client",
        written=[n for n in economics.ECONOMIC_INPUTS["client"] if getattr(profile, n) is not None],
    )
    await require_role(session, org_id, actor_id, Role.admin)
    tag = await _insert_tag(session, org_id, TagKind.client, name, None)
    # Normalize a VIES-form VAT id ("IT09876543210") into IdPaese + bare
    # IdCodice (FatturaPA IdCodice carries no country prefix).
    country_code, vat_number = normalize_vat(profile.vat_number, profile.country_code)
    if not is_valid_vat_code(vat_number, country_code):
        raise DomainError(MessageCode.INVOICE_INVALID, detail=f"client vat_number '{vat_number}'")
    tax_code = _checked_tax_code(
        profile.tax_code, country=profile.country, country_code=country_code
    )
    session.add(_new_client_profile(tag.id, org_id, profile, country_code, vat_number, tax_code))
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag.id,
        action="create_client",
    )
    return tag


async def _find_client_by_fiscal_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    country_code: str | None,
    vat_number: str | None,
    tax_code: str | None,
) -> Tag | None:
    """The client tag whose profile matches the fiscal identity: by (country,
    VAT) when a VAT is present, else by codice fiscale. RLS-scoped + explicit
    org filter."""
    stmt = (
        select(Tag)
        .join(ClientProfile, ClientProfile.tag_id == Tag.id)
        .where(Tag.org_id == org_id, Tag.kind == TagKind.client)
    )
    if vat_number:
        stmt = stmt.where(
            ClientProfile.country_code == country_code,
            ClientProfile.vat_number == vat_number,
        )
    else:
        stmt = stmt.where(ClientProfile.tax_code == tax_code)
    return (await session.execute(stmt.limit(1))).scalar_one_or_none()


async def _insert_client_tag_dedup(
    session: AsyncSession, org_id: uuid.UUID, name: str, disambiguator: str | None
) -> Tag:
    """Insert a client tag; if the name is taken by a differently-identified
    client, disambiguate (the fiscal-id resolve already missed, so a name clash
    is a genuinely different counterpart)."""
    try:
        return await _insert_tag(session, org_id, TagKind.client, name[:120], None)
    except DomainError:
        suffix = disambiguator or uuid.uuid4().hex[:6]
        alt = f"{name} ({suffix})"[:120]
        try:
            return await _insert_tag(session, org_id, TagKind.client, alt, None)
        except DomainError:
            uniq = f"{name} ({uuid.uuid4().hex[:8]})"[:120]
            return await _insert_tag(session, org_id, TagKind.client, uniq, None)


async def resolve_or_create_client(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    profile: ClientInput,
) -> Tag:
    """MEMBER-authorized resolve-or-create for an invoice recipient (task
    19b7e874). The issuer-API-key compose path may pass inline cessionario data
    instead of a pre-created ``client_tag_id``; this is deliberately member-level
    (NOT the admin-gated ``create_client``) so an issuer key can invoice a new
    counterpart without holding the client-directory admin right -- while a
    confused deputy still cannot do arbitrary client CRUD. Idempotent on the
    fiscal identity: an existing (country, VAT) or codice-fiscale match is reused."""
    await require_role(session, org_id, actor_id, Role.member)
    country_code, vat_number = normalize_vat(profile.vat_number, profile.country_code)
    if vat_number and not is_valid_vat_code(vat_number, country_code):
        raise DomainError(MessageCode.INVOICE_INVALID, detail=f"client vat_number '{vat_number}'")
    tax_code = _checked_tax_code(
        profile.tax_code, country=profile.country, country_code=country_code
    )
    if not vat_number and not tax_code:
        raise DomainError(
            MessageCode.INVOICE_INVALID, detail="client requires vat_number or tax_code"
        )
    existing = await _find_client_by_fiscal_id(
        session,
        org_id=org_id,
        country_code=country_code,
        vat_number=vat_number,
        tax_code=tax_code,
    )
    if existing is not None:
        return existing
    tag = await _insert_client_tag_dedup(session, org_id, name, vat_number or tax_code)
    session.add(_new_client_profile(tag.id, org_id, profile, country_code, vat_number, tax_code))
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag.id,
        action="resolve_or_create_client",
    )
    return tag


_DEFAULT_CLIENT_NAME = "Personal"
_DEFAULT_PROJECT_NAME = "General"


async def _remember_default(
    session: AsyncSession,
    org: Organization | None,
    settings: dict[str, object],
    key: str,
    tag_id: uuid.UUID,
) -> None:
    """Best-effort: cache the default tag id in organizations.settings
    as a fast path. Only a cache — correctness no longer depends on it
    (the natural key does), so an RLS-hidden Organization row (org is
    None) or an already-current pointer is simply skipped."""
    if org is None or settings.get(key) == str(tag_id):
        return
    org.settings = {**settings, key: str(tag_id)}
    await session.flush()


async def _ensure_default_tag(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    kind: TagKind,
    name: str,
    settings_key: str,
) -> tuple[uuid.UUID, bool]:
    """Get-or-create the singleton default tag, idempotent on the
    natural key ``uq_tags(org_id, kind, name)``. The settings pointer
    is only a fast-path cache: a path that creates the default without
    persisting the pointer (or where the Organization row is RLS-hidden,
    so ``org is None`` and the pointer is never written) can no longer
    cause a duplicate-insert ``tag.duplicate``. Returns (tag_id,
    created)."""
    org = (
        await session.execute(select(Organization).where(Organization.id == org_id))
    ).scalar_one_or_none()
    settings = dict(org.settings) if org and org.settings else {}
    cur = settings.get(settings_key)
    if cur is not None:
        exists = (
            await session.execute(
                select(Tag.id).where(
                    Tag.id == uuid.UUID(str(cur)),
                    Tag.org_id == org_id,
                    Tag.kind == kind,
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            return uuid.UUID(str(cur)), False
    # Authoritative: (org_id, kind, name) is unique, so an existing
    # default tag — created by any sibling path, in any order — is THE
    # default. Reuse it instead of colliding on insert.
    # The org_id predicate is explicit rather than left to RLS: the
    # CI/dev role is BYPASSRLS (migration 0029), and without it this
    # resolves another tenant's "Personal" and _remember_default then
    # records a FOREIGN tag as this org's default.
    existing = (
        await session.execute(
            select(Tag.id).where(Tag.org_id == org_id, Tag.kind == kind, Tag.name == name)
        )
    ).scalar_one_or_none()
    if existing is not None:
        await _remember_default(session, org, settings, settings_key, existing)
        return existing, False
    try:
        tag = await _insert_tag(session, org_id, kind, name, None)
    except DomainError as exc:
        # Lost a concurrent race: re-resolve the now-existing row.
        if exc.code is not MessageCode.TAG_DUPLICATE:
            raise
        raced = (
            await session.execute(select(Tag.id).where(Tag.kind == kind, Tag.name == name))
        ).scalar_one_or_none()
        if raced is None:
            raise
        await _remember_default(session, org, settings, settings_key, raced)
        return raced, False
    await _remember_default(session, org, settings, settings_key, tag.id)
    return tag.id, True


async def ensure_default_client(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> uuid.UUID:
    """Every project belongs to a client; a workspace always has a
    default ("Personal") for personal projects/tasks. Idempotent on the
    natural key (not a denormalized pointer). System action (no role
    gate) so a member can create a project."""
    tag_id, created = await _ensure_default_tag(
        session,
        org_id=org_id,
        kind=TagKind.client,
        name=_DEFAULT_CLIENT_NAME,
        settings_key="default_client_tag_id",
    )
    if not created:
        return tag_id
    session.add(ClientProfile(tag_id=tag_id, org_id=org_id, legal_name=_DEFAULT_CLIENT_NAME))
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="ensure_default_client",
    )
    return tag_id


async def ensure_default_project(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> uuid.UUID:
    """Every task belongs to a project (and thus, transitively, to a
    client). A workspace always has a default ("General") project under
    the default ("Personal") client for otherwise-orphan tasks.
    Idempotent on the natural key. The default client is ensured first
    so a fresh workspace gets the full chain in any call order.

    An already-existing default project has its profile verified, not
    trusted: invariant (d) is what every project->client lookup reads
    (``tag_assignment._client_of_project``), so a missing profile row --
    or a ``client_tag_id`` NULLed by the ``ON DELETE SET NULL`` FK when
    a client tag was purged -- would fail every orphan-task creation in
    the workspace. One indexed lookup by PK, and the state converges."""
    client_id = await ensure_default_client(session, org_id=org_id, actor_id=actor_id)
    tag_id, created = await _ensure_default_tag(
        session,
        org_id=org_id,
        kind=TagKind.project,
        name=_DEFAULT_PROJECT_NAME,
        settings_key="default_project_tag_id",
    )
    if created:
        session.add(ProjectProfile(tag_id=tag_id, org_id=org_id, client_tag_id=client_id))
    else:
        prof = (
            await session.execute(select(ProjectProfile).where(ProjectProfile.tag_id == tag_id))
        ).scalar_one_or_none()
        if prof is None:
            session.add(ProjectProfile(tag_id=tag_id, org_id=org_id, client_tag_id=client_id))
        elif prof.client_tag_id is None:
            prof.client_tag_id = client_id
        else:
            return tag_id
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="ensure_default_project",
    )
    return tag_id


async def create_project(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    client_tag_id: uuid.UUID | None = None,
    budget: Decimal | None = None,
    color: str | None = None,
    description: str | None = None,
) -> Tag:
    # First, before anything is read: an economic input is the owner's to
    # write, with the same refusal whatever the target (docs/adr/0109).
    await economics.grant_to_write(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="project",
        written=["budget"] if budget is not None else [],
    )
    await require_role(session, org_id, actor_id, Role.admin)
    if client_tag_id is None:
        # Every project belongs to a client; default to "Personal".
        client_tag_id = await ensure_default_client(session, org_id=org_id, actor_id=actor_id)
    else:
        client = await session.execute(
            select(Tag.id).where(Tag.id == client_tag_id, Tag.kind == TagKind.client)
        )
        if client.scalar_one_or_none() is None:
            raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    # The project's colour is the project tag's colour (single source).
    tag = await _insert_tag(session, org_id, TagKind.project, name, color)
    session.add(
        ProjectProfile(
            tag_id=tag.id,
            org_id=org_id,
            client_tag_id=client_tag_id,
            budget=budget,
            description=description,
        )
    )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag.id,
        action="create_project",
    )
    return tag


_TAG_ACTIVE = TAG_ACTIVE
_TAG_ARCHIVED = "archived"


async def list_tags(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    kind: TagKind | None = None,
    for_project: uuid.UUID | None = None,
    for_client: uuid.UUID | None = None,
    include_archived: bool = False,
    manage: bool = False,
    q: str | None = None,
    limit: int | None = None,
    recent: bool = False,
) -> list[Tag]:
    """List tags (RLS-scoped to the tenant).

    ``include_archived`` is False by default: an archived tag must not
    appear on ANY selection/filter surface (task/note pickers, the
    graph, memory) -- excluding it here is the single root fix, every
    caller inherits it. The Tag manager passes ``include_archived=True``
    so an archived tag can still be un-archived. (An already-attached
    archived tag still renders via the owning entity's own serializer,
    so it remains removable -- that path does not go through here.)

    ``for_project`` / ``for_client`` are the focus scope: when the SPA
    focus is a project (resp. a client) only tags that are GLOBAL (no
    ``tag_scope`` rows) OR scoped to that project/client (or, for a
    project, to its client; for a client, to any of its projects) are
    returned, so /graph and /tags stop offering tags of other clients
    and of projects not under the focused client. They are mutually
    compatible (a tag visible under either is included); the SPA sends
    at most one. With neither passed the behaviour is unchanged except
    the archived exclusion above.

    ``manage`` selects the Tag-manager surface (as opposed to the
    TagPicker / graph "Filter by tags" chips). On filter surfaces a
    GLOBAL generic tag (no ``tag_scope`` rows) is hidden under a focus —
    the reported "leak". The manager is the opposite case: it is where a
    global tag gets a "Restrict to..." added, so it must show global
    generics even under a focus, otherwise an unrestricted tag is
    unreachable while a focus is active (the reported bug). The
    structural client/project ownership constraint is unaffected: other
    clients' structural tags stay hidden under a focus on both surfaces."""
    # Explicit org filter on top of RLS (defense-in-depth): a read must
    # not leak across tenants even on a path where the RLS GUC is unset
    # (the SECURITY DEFINER + FORCE RLS gotcha seen in #48/#125).
    stmt = select(Tag).where(Tag.org_id == org_id).order_by(Tag.kind, Tag.name)
    if kind is not None:
        stmt = stmt.where(Tag.kind == kind)
    if not include_archived:
        stmt = stmt.where(Tag.status == _TAG_ACTIVE)
    # The set of scope targets a tag may be scoped to for it to be
    # "visible under the current focus": the project/client itself plus
    # the transitively related client/projects. Empty when no focus is
    # passed (the scope filter is then skipped entirely).
    targets: set[uuid.UUID] = set()
    if for_project is not None:
        targets.add(for_project)
        prof = (
            await session.execute(
                select(ProjectProfile.client_tag_id).where(ProjectProfile.tag_id == for_project)
            )
        ).scalar_one_or_none()
        if prof is not None:
            targets.add(prof)
    if for_client is not None:
        targets.add(for_client)
        # Resolve client -> its projects (ProjectProfile.client_tag_id),
        # mirroring how ``for_project`` resolves project -> its client:
        # a tag scoped to any project of this client is visible too.
        client_projects = (
            (
                await session.execute(
                    select(ProjectProfile.tag_id).where(ProjectProfile.client_tag_id == for_client)
                )
            )
            .scalars()
            .all()
        )
        targets.update(client_projects)
    if targets:
        tlist = list(targets)
        in_scope = select(TagScope.tag_id).where(TagScope.target_tag_id.in_(tlist))
        # Generic tags ("Filter by tags" chips) are global by nature
        # (no TagScope rows), so without this they showed under ANY
        # focus — the 4x-reported leak. Under a focus a generic tag is
        # relevant only if it is explicitly scoped to the focus OR is
        # actually applied to an entity (task/note/memory blob) that
        # itself belongs to the focused client/project (i.e. carries a
        # focus structural tag in `tlist`). No focus -> this whole
        # block is skipped and everything shows (unchanged).
        focus_tasks = select(TaskTag.task_id).where(TaskTag.tag_id.in_(tlist))
        focus_notes = select(NoteTag.note_id).where(NoteTag.tag_id.in_(tlist))
        focus_blobs = select(MemoryBlobTag.blob_id).where(MemoryBlobTag.tag_id.in_(tlist))
        used_in_focus = (
            select(TaskTag.tag_id)
            .where(TaskTag.task_id.in_(focus_tasks))
            .union(
                select(NoteTag.tag_id).where(NoteTag.note_id.in_(focus_notes)),
                select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id.in_(focus_blobs)),
            )
        )
        generic_ok = or_(Tag.id.in_(in_scope), Tag.id.in_(used_in_focus))
        if manage:
            # Manager surface: a GLOBAL generic (no tag_scope rows at all)
            # must stay reachable under a focus, since the manager is
            # where its "Restrict to..." gets added. Filter surfaces keep
            # the stricter rule above (the leak fix).
            scoped_generics = select(TagScope.tag_id)
            generic_ok = or_(generic_ok, Tag.id.not_in(scoped_generics))
        # Client/project tags are INTRINSICALLY owned (a client tag, a
        # project tag belonging to a client) and almost never carry
        # TagScope rows, so the rule above would always show them. Under
        # a focus they must be constrained by ownership: only the
        # focused client itself and the project tags whose
        # ProjectProfile.client_tag_id is in the resolved targets (plus
        # any target id directly). Other clients' client/project tags
        # are hidden — this is the reported bug.
        owned_projects = select(ProjectProfile.tag_id).where(
            ProjectProfile.client_tag_id.in_(tlist)
        )
        structural = Tag.kind.in_([TagKind.client, TagKind.project])
        structural_ok = or_(Tag.id.in_(tlist), Tag.id.in_(owned_projects))
        stmt = stmt.where(
            or_(
                and_(structural, structural_ok),
                and_(structural.is_(False), generic_ok),
            )
        )
    # A tag list is not a bounded set. One client tag per paying customer means
    # a picker that enumerates them stops working long before the data does, so
    # the surfaces that used to render everything now SEARCH: ``q`` narrows and
    # ``limit`` caps, and ``recent`` orders by what has actually been used
    # rather than alphabetically, which is what makes an empty search box
    # useful instead of arbitrary.
    if q:
        needle = f"%{q.strip().lower()}%"
        stmt = stmt.where(func.lower(Tag.name).like(needle))
    if recent:
        # ``order_by(None)`` first: a second order_by APPENDS, so without the
        # reset the base alphabetical order would win and "recent" would order
        # by nothing at all -- silently, which is how it was caught by a test
        # and not by reading.
        activity = _tag_activity_subquery(org_id)
        stmt = (
            stmt.outerjoin(activity, activity.c.tag_id == Tag.id)
            .order_by(None)
            .order_by(activity.c.last_used.desc().nullslast(), Tag.name)
        )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await session.execute(stmt)).scalars().all())


def _tag_activity_subquery(org_id: uuid.UUID) -> Any:
    """When each tag was last USED, derived from what it is attached to.

    Nothing records the moment a tag is applied: ``task_tag`` and ``note_tag``
    are two FK columns with no timestamp. So "recent" is read off the things
    themselves -- the tasks and notes carrying the tag, and for a client tag the
    invoices issued to it, which is the signal that matters when the tag came
    from a payment connector.

    Derived rather than denormalised on purpose: a ``last_used_at`` column would
    add a write to every tagging, start with no history, and drift when a tag is
    REMOVED from its last entity. This cannot drift -- it is a view of the
    truth -- and it costs a bounded aggregate because every caller pairs it with
    a limit.
    """
    used = (
        select(TaskTag.tag_id.label("tag_id"), Task.updated_at.label("ts"))
        .join(Task, Task.id == TaskTag.task_id)
        .where(Task.org_id == org_id)
        .union_all(
            select(NoteTag.tag_id.label("tag_id"), Note.updated_at.label("ts"))
            .join(Note, Note.id == NoteTag.note_id)
            .where(Note.org_id == org_id),
            select(Invoice.client_tag_id.label("tag_id"), Invoice.created_at.label("ts")).where(
                Invoice.org_id == org_id
            ),
        )
        .subquery()
    )
    return (
        select(used.c.tag_id, func.max(used.c.ts).label("last_used"))
        .group_by(used.c.tag_id)
        .subquery()
    )


async def scopes_by_tag(
    session: AsyncSession, *, tag_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Batched tag -> its scope target ids (empty list = global)."""
    out: dict[uuid.UUID, list[uuid.UUID]] = {}
    if not tag_ids:
        return out
    rows = await session.execute(
        select(TagScope.tag_id, TagScope.target_tag_id).where(TagScope.tag_id.in_(tag_ids))
    )
    for tid, target in rows.all():
        out.setdefault(tid, []).append(target)
    return out


async def set_tag_scope(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    tag_id: uuid.UUID,
    target_ids: Sequence[uuid.UUID],
) -> None:
    """Replace a tag's scope with ``target_ids`` (each a project or
    client tag). Empty => global."""
    await require_role(session, org_id, actor_id, Role.admin)
    await get_tag(session, org_id=org_id, tag_id=tag_id)
    valid = {
        r
        for (r,) in (
            await session.execute(
                select(Tag.id).where(
                    Tag.id.in_(list(target_ids)),
                    Tag.kind.in_([TagKind.project, TagKind.client]),
                )
            )
        ).all()
    }
    bad = set(target_ids) - valid
    if bad:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    await session.execute(delete(TagScope).where(TagScope.tag_id == tag_id))
    for target in valid:
        session.add(TagScope(org_id=org_id, tag_id=tag_id, target_tag_id=target))
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="set_scope",
        diff={"targets": str(len(valid))},
    )


async def get_tag(session: AsyncSession, *, org_id: uuid.UUID, tag_id: uuid.UUID) -> Tag:
    # Explicit org filter on top of RLS (defense-in-depth, see list_tags).
    tag = (
        await session.execute(select(Tag).where(Tag.id == tag_id, Tag.org_id == org_id))
    ).scalar_one_or_none()
    if tag is None:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    return tag


async def list_clients(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    q: str | None = None,
    limit: int | None = None,
    recent: bool = False,
    include_archived: bool = False,
) -> list[tuple[Tag, ClientProfile]]:
    """Clients, searchable and capped.

    ``q`` matches the name, the VAT number and the codice fiscale, because the
    identifier an operator has in hand is often the fiscal one -- from a bank
    line, a provider dashboard, a customer's email -- and searching a client by
    name they cannot remember is the case this is for.

    ``include_archived`` is False by default, for the same reason as in
    ``list_tags``: a client is a tag, archiving one means "stop offering
    it", and this is the endpoint behind every client picker (the focus
    search, the quick-add select, the new-invoice select). Excluding it
    here is the single root fix -- filtering in one dropdown would leave
    the other three leaking.

    The opt-in is for the two callers that ask a different question:
    the Clients page (which must still see an archived client to
    un-archive or purge it) and any caller resolving a HISTORICAL
    reference -- the invoice list turning ``client_tag_id`` into a name
    and a tariffa, ``mycelium client show``. Archiving hides a client
    from the pickers; it never orphans what it already holds.

    The status predicate deliberately precedes ``q``/``recent``/``limit``:
    a ``limit`` applied on top of an unfiltered set would silently return
    fewer than ``limit`` live clients.
    """
    stmt = (
        select(Tag, ClientProfile)
        .join(ClientProfile, ClientProfile.tag_id == Tag.id)
        .where(Tag.kind == TagKind.client, Tag.org_id == org_id)
        .order_by(Tag.name)
    )
    if not include_archived:
        stmt = stmt.where(Tag.status == _TAG_ACTIVE)
    if q:
        needle = f"%{q.strip().lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(Tag.name).like(needle),
                func.lower(ClientProfile.legal_name).like(needle),
                func.lower(func.coalesce(ClientProfile.vat_number, "")).like(needle),
                func.lower(func.coalesce(ClientProfile.tax_code, "")).like(needle),
            )
        )
    if recent:
        # ``order_by(None)`` first: a second order_by APPENDS, so without the
        # reset the base alphabetical order would win and "recent" would order
        # by nothing at all -- silently, which is how it was caught by a test
        # and not by reading.
        activity = _tag_activity_subquery(org_id)
        stmt = (
            stmt.outerjoin(activity, activity.c.tag_id == Tag.id)
            .order_by(None)
            .order_by(activity.c.last_used.desc().nullslast(), Tag.name)
        )
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = await session.execute(stmt)
    return [(t, p) for t, p in rows.all()]


async def list_projects(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    include_archived: bool = False,
    q: str | None = None,
    limit: int | None = None,
    recent: bool = False,
    client_tag_id: uuid.UUID | None = None,
) -> list[tuple[Tag, ProjectProfile]]:
    """Projects with their profile. Archived excluded by default.

    Same rule as ``list_clients`` / ``list_tags``, and the same opt-in:
    the Clients & projects page needs the archived rows to un-archive or
    purge them, and a caller that reads this list as the project ->
    client MAP (the focus chip's project name, the client<->project
    coupling behind a task's or a note's tag picker) needs the row of a
    project an existing entity still carries.

    ``q`` / ``limit`` / ``recent`` mirror ``list_clients`` exactly. They
    were missing here, and the asymmetry was not harmless: this is the
    endpoint behind every project picker, so a caller that wanted the
    same typeahead its client picker already had could only fetch every
    project and match locally -- a second implementation of the match the
    sibling function performs in SQL, on a list that grows without bound.

    ``client_tag_id`` narrows to one client's projects. A project has
    exactly one client, so this is the natural second step of a picker
    that has just been told which client it is filing into, and doing it
    here keeps the caller from having to know how the coupling is
    stored.

    The status predicate deliberately precedes ``q``/``recent``/``limit``,
    for the reason ``list_clients`` gives: a ``limit`` applied on top of
    an unfiltered set silently returns fewer than ``limit`` live rows.
    """
    stmt = (
        select(Tag, ProjectProfile)
        .join(ProjectProfile, ProjectProfile.tag_id == Tag.id)
        .where(Tag.kind == TagKind.project, Tag.org_id == org_id)
        .order_by(Tag.name)
    )
    if not include_archived:
        stmt = stmt.where(Tag.status == _TAG_ACTIVE)
    if client_tag_id is not None:
        stmt = stmt.where(ProjectProfile.client_tag_id == client_tag_id)
    if q:
        needle = f"%{q.strip().lower()}%"
        stmt = stmt.where(func.lower(Tag.name).like(needle))
    if recent:
        # ``order_by(None)`` first: a second order_by APPENDS, so without
        # the reset the alphabetical order would win and "recent" would
        # order by nothing at all -- the failure the client-side twin was
        # caught on by a test rather than by reading.
        activity = _tag_activity_subquery(org_id)
        stmt = (
            stmt.outerjoin(activity, activity.c.tag_id == Tag.id)
            .order_by(None)
            .order_by(activity.c.last_used.desc().nullslast(), Tag.name)
        )
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = await session.execute(stmt)
    return [(t, p) for t, p in rows.all()]


#: Fields ``fill_client_gaps`` may write. Deliberately the fiscal identity and
#: the postal address only: the billing preferences (series, IBAN, rates, PDF
#: locale) are the org's own choices about a client and no external system gets
#: to express an opinion on them.
_FILLABLE_CLIENT_FIELDS = (
    "first_name",
    "last_name",
    "country_code",
    "vat_number",
    "tax_code",
    "address",
    "civic_number",
    "postal_code",
    "city",
    "province",
    "country",
    "sdi_code",
    "pec",
)


async def fill_client_gaps(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    tag_id: uuid.UUID,
    profile: ClientInput,
) -> list[str]:
    """Fill EMPTY fiscal/address fields on a client. Never overwrite.

    The door an inbound connector uses to enrich a counterpart from a payment
    provider's customer record, and the reason it is a separate function from
    ``update_client`` rather than a flag on it:

    - it is MEMBER level, because it cannot destroy anything. ``update_client``
      is admin-gated precisely because it can overwrite, and a webhook must not
      hold that power;
    - it only ever fills a hole. A value a human curated -- a corrected address,
      a codice destinatario typed in by hand -- always wins over whatever an
      external system says later, so a stale provider record can never quietly
      undo an operator's fix. That is what makes it safe to run unattended on
      every customer event.

    Returns the names of the fields it actually filled, for the audit diff.
    """
    await require_role(session, org_id, actor_id, Role.member)
    row = (
        await session.execute(select(ClientProfile).where(ClientProfile.tag_id == tag_id))
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)

    country_code, vat_number = normalize_vat(profile.vat_number, profile.country_code)
    incoming: dict[str, object | None] = {
        f: getattr(profile, f, None) for f in _FILLABLE_CLIENT_FIELDS
    }
    incoming["country_code"] = country_code
    incoming["vat_number"] = vat_number
    incoming["sdi_code"] = _checked_sdi_code(profile.sdi_code)
    incoming["tax_code"] = _checked_tax_code(
        profile.tax_code,
        country=profile.country or row.country,
        country_code=country_code or row.country_code,
    )

    filled: list[str] = []
    for field, value in incoming.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        current = getattr(row, field, None)
        if current is not None and str(current).strip():
            continue  # a curated value always wins
        setattr(row, field, value)
        filled.append(field)
    if not filled:
        return []
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="fill_client_gaps",
        diff={"filled": filled},
    )
    return filled


async def update_client(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    tag_id: uuid.UUID,
    name: str | None = None,
    # Widened from ``str | None`` (the historical shape: client text
    # fields) to accept the typed payment defaults (int for net-days,
    # bool for default_billable) introduced in migration 0080.
    fields: dict[str, object] | None = None,
) -> None:
    """Edit a client's name and its invoicing card (ClientProfile)."""
    # First, before anything is read: an economic input is the owner's to
    # write, with the same refusal whatever the target (docs/adr/0109).
    await economics.grant_to_write(
        session, org_id=org_id, actor_id=actor_id, entity="client", written=(fields or {}).keys()
    )
    await require_role(session, org_id, actor_id, Role.admin)
    tag = await get_tag(session, org_id=org_id, tag_id=tag_id)
    if tag.kind is not TagKind.client:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    prof = (
        await session.execute(select(ClientProfile).where(ClientProfile.tag_id == tag_id))
    ).scalar_one_or_none()
    if prof is None:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    if name is not None:
        tag.name = name
        tag.version += 1
    flds = fields or {}
    # Payment-method enums (FatturaPA TPxx/MPxx) and net-days range are
    # validated before they touch the row; the XML build never sees a
    # value outside the SdI table.
    if "default_payment_conditions_code" in flds:
        from mycelium_core.services.payment_methods import validate_condizioni as _vc

        flds["default_payment_conditions_code"] = _vc(flds["default_payment_conditions_code"])  # type: ignore[arg-type]
    if "default_payment_method_code" in flds:
        from mycelium_core.services.payment_methods import validate_modalita as _vm

        flds["default_payment_method_code"] = _vm(flds["default_payment_method_code"])  # type: ignore[arg-type]
    if "default_payment_terms_days" in flds:
        from mycelium_core.services.payment_methods import validate_terms_days as _vt

        flds["default_payment_terms_days"] = _vt(flds["default_payment_terms_days"])  # type: ignore[arg-type]
    if "invoice_date_format" in flds:
        flds["invoice_date_format"] = validate_date_format(flds["invoice_date_format"])  # type: ignore[arg-type]
    for k, v in flds.items():
        setattr(prof, k, v)
    if "vat_number" in flds or "country_code" in flds:
        prof.country_code, prof.vat_number = normalize_vat(prof.vat_number, prof.country_code)
        if not is_valid_vat_code(prof.vat_number, prof.country_code):
            raise DomainError(
                MessageCode.INVOICE_INVALID, detail=f"client vat_number '{prof.vat_number}'"
            )
    if "sdi_code" in flds:
        prof.sdi_code = _checked_sdi_code(prof.sdi_code)
    if "tax_code" in flds or "country" in flds or "country_code" in flds:
        prof.tax_code = _checked_tax_code(
            prof.tax_code, country=prof.country, country_code=prof.country_code
        )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="update_client",
    )


async def update_project(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    tag_id: uuid.UUID,
    name: str | None = None,
    fields: dict[str, object] | None = None,
) -> None:
    """Edit a project's name, colour and profile card.

    ``fields`` is filtered through an explicit whitelist instead of
    being blind-``setattr``'d over the row. Two keys are deliberately
    out of it: ``client_tag_id`` is structural, so it is routed through
    ``reassign_project_client`` (which drags every dependent task and
    note along) and an explicit ``None`` is refused -- invariant (d),
    a project without a client cannot exist; ``workflow_id`` has its own
    optimistic-concurrency door (``workflow.set_project_workflow``) and
    must not be smuggled past its version check. Any other key is
    ignored. Billable and the hourly rate are client defaults now."""
    # First, before anything is read: an economic input is the owner's to
    # write, with the same refusal whatever the target (docs/adr/0109).
    await economics.grant_to_write(
        session, org_id=org_id, actor_id=actor_id, entity="project", written=(fields or {}).keys()
    )
    await require_role(session, org_id, actor_id, Role.admin)
    tag = await get_tag(session, org_id=org_id, tag_id=tag_id)
    if tag.kind is not TagKind.project:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    prof = (
        await session.execute(select(ProjectProfile).where(ProjectProfile.tag_id == tag_id))
    ).scalar_one_or_none()
    if prof is None:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    flds = dict(fields or {})
    if "client_tag_id" in flds:
        # ``get`` + ``is not None`` (the previous guard) let an explicit
        # null through and NULLed the FK: the caller stated a value, so
        # the null is a request, not an absence.
        requested = flds.pop("client_tag_id")
        if requested is None:
            raise DomainError(MessageCode.PROJECT_CLIENT_REQUIRED)
        if not isinstance(requested, uuid.UUID):
            raise DomainError(MessageCode.TAG_KIND_MISMATCH)
        if requested != prof.client_tag_id:
            await reassign_project_client(
                session,
                org_id=org_id,
                actor_id=actor_id,
                project_tag_id=tag_id,
                new_client_tag_id=requested,
            )
    tag_dirty = False
    if name is not None:
        tag.name = name
        tag_dirty = True
    # Colour is a tag attribute (single source), not a profile column.
    if "color" in flds:
        tag.color = flds.pop("color")  # type: ignore[assignment]
        tag_dirty = True
    if tag_dirty:
        tag.version += 1
    for k, v in flds.items():
        if k in _PROJECT_PATCHABLE_FIELDS:
            setattr(prof, k, v)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="update_project",
    )


async def reassign_project_client(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_tag_id: uuid.UUID,
    new_client_tag_id: uuid.UUID,
) -> None:
    """Move a project under another client, dragging every task and note
    that carries it into the new client in the SAME transaction.

    Invariant (c) -- an entity carrying a project carries THAT project's
    client -- is a property of the subgraph, not of the profile row:
    updating ``project_profile.client_tag_id`` alone leaves every
    dependent entity tagged with the previous client, which is exactly
    the drift that produced the violations measured in production.

    This function owns the gate (admin, both tags org-scoped and of the
    right kind) and the profile write; the carriers are re-tagged by
    ``tag_assignment.rebind_project_client``, because a structural
    junction row is written nowhere else (docs/adr/0003)."""
    # Lazy import: tag_assignment imports this module at import time.
    from mycelium_core.services import tag_assignment

    await require_role(session, org_id, actor_id, Role.admin)
    tag = await get_tag(session, org_id=org_id, tag_id=project_tag_id)
    if tag.kind is not TagKind.project:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    client = await get_tag(session, org_id=org_id, tag_id=new_client_tag_id)
    if client.kind is not TagKind.client:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    prof = (
        await session.execute(select(ProjectProfile).where(ProjectProfile.tag_id == project_tag_id))
    ).scalar_one_or_none()
    if prof is None:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    previous_client_tag_id = prof.client_tag_id
    prof.client_tag_id = new_client_tag_id
    await session.flush()
    await tag_assignment.rebind_project_client(
        session,
        org_id=org_id,
        project_tag_id=project_tag_id,
        client_tag_id=new_client_tag_id,
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=project_tag_id,
        action="reassign_project_client",
        diff={
            "previous_client_tag_id": (
                str(previous_client_tag_id) if previous_client_tag_id is not None else None
            ),
            "client_tag_id": str(new_client_tag_id),
        },
    )


async def find_tag_by_name(
    session: AsyncSession, *, org_id: uuid.UUID, kind: TagKind, name: str
) -> Tag:
    """Resolve a tag by exact name within a kind. Raises NotFound if
    none, TAG_AMBIGUOUS if more than one (docs/adr/0021: confirm,
    never guess)."""
    rows = list(
        (
            await session.execute(
                select(Tag).where(Tag.kind == kind, Tag.name == name, Tag.org_id == org_id)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    if len(rows) > 1:
        raise DomainError(MessageCode.TAG_AMBIGUOUS, name=name)
    return rows[0]


async def update_tag(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    tag_id: uuid.UUID,
    expected_version: int,
    name: str | None = None,
    color: str | None = None,
    status: str | None = None,
) -> int:
    tag = await get_tag(session, org_id=org_id, tag_id=tag_id)
    minimum = Role.member if tag.kind in _MEMBER_TAG_KINDS else Role.admin
    await require_role(session, org_id, actor_id, minimum)
    values: dict[str, str] = {}
    if name is not None:
        values["name"] = name
    if color is not None:
        values["color"] = color
    if status is not None:
        values["status"] = status
    new_version = await optimistic_update(
        session,
        Tag,
        pk=tag_id,
        expected_version=expected_version,
        values=values,
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="update",
        diff=values,
    )
    return new_version


# --- Memory channels (controlled, seeded vocabulary; FR-8) ---------
#
# A memory channel is a ``memory_channel`` tag whose ``system_key`` is a
# stable slug. Integrations (email ingest, Telegram) resolve their
# target channel by this key, never by a user-chosen name. The
# canonical channels are seeded idempotently per tenant; the platform
# admin may add custom (keyless or keyed) channels via /memory/channels.
# Enable/disable reuses the pre-existing tag ``status`` soft-state
# ('active' vs 'archived', the same one ``list_tags`` filters on); a
# disabled channel is not a valid write/search target. Seeded channels
# are renamable but their key is immutable and they are not deletable
# (disable instead).
_CHANNEL_ACTIVE = _TAG_ACTIVE
_CHANNEL_DISABLED = _TAG_ARCHIVED

# slug -> human (English) name. Order is the seed/list order. ``email``
# and ``telegram`` are seeded for determinism (a future ingest needs a
# stable, well-known target) but are NOT yet usable channels: their
# ingestion is not implemented, so ``_CONFIGURED_KEYS`` filters them out
# of the list/select responses until the integration exists. ``note``
# is the channel note-derived memory lands on (notes.transcribe writes
# with channel_key="note").
CANONICAL_MEMORY_CHANNELS: tuple[tuple[str, str], ...] = (
    ("email", "Email"),
    ("telegram", "Telegram"),
    ("manual", "Manual"),
    ("agent", "Agent"),
    ("note", "Note"),
    ("task", "Tasks"),
)
_CANONICAL_KEYS: frozenset[str] = frozenset(k for k, _ in CANONICAL_MEMORY_CHANNELS)

# Channels actually usable today. ``manual``/``agent``/``note``/``task``
# are intrinsically usable; ``email`` is now wired (task 2a901dee: synced
# messages ingest into this channel per-account). ``telegram`` stays
# seeded-but-hidden until its integration ships. A custom channel added by
# a platform admin is not in this set but IS configured (it was
# deliberately created), so the membership test is
# "system_key in _CONFIGURED_KEYS OR not a canonical (seeded) key".
# ``task`` is written by the task-search resync listener (one blob per
# task, rendered from title + description + checklist).
_CONFIGURED_KEYS: frozenset[str] = frozenset({"manual", "agent", "note", "task", "email"})

# Short English description per seeded channel (rendered read-only in
# the channel picker). Custom channels have no description (None).
_CHANNEL_DESCRIPTIONS: dict[str, str] = {
    "manual": "Written by you in the app",
    "agent": "Written by the assistant",
    "note": "Captured from your notes",
    "task": "Indexed from your tasks",
    "email": "Ingested from your synced email",
}


def channel_description(system_key: str | None) -> str | None:
    """Read-only description for a channel, keyed by ``system_key``;
    None for a keyless/custom channel (no canned copy)."""
    if system_key is None:
        return None
    return _CHANNEL_DESCRIPTIONS.get(system_key)


def _channel_configured(system_key: str | None) -> bool:
    """A channel is exposed in the list/select surface when it is one
    of the intrinsically-usable seeded keys, OR it is not a canonical
    (seeded) key at all -- i.e. a custom channel a platform admin
    deliberately created. The seeded-but-not-yet-implemented ``telegram``
    channel is filtered out."""
    if system_key in _CONFIGURED_KEYS:
        return True
    return system_key not in _CANONICAL_KEYS


async def ensure_default_memory_channels(session: AsyncSession, *, org_id: uuid.UUID) -> None:
    """Seed the canonical memory channels for a tenant, idempotent.

    Mirrors the lazy ``ensure_default_*`` bootstrap shape (called from
    the same surfaces that need them, e.g. ``GET /memory/channels`` and
    the memory write/search entry points), so a fresh tenant always has
    them regardless of call order. System action (no role gate) so any
    member listing channels triggers the one-time seed.

    Idempotency is guarded by an existence query on
    ``(org_id, system_key, kind=memory_channel)`` per channel -- NOT via
    ``organizations.settings`` -- so it never collides with the
    client/project default-tag settings keys and is safe to call
    repeatedly and from any order (it is a distinct ``kind`` with its
    own unique surface, the 0042 partial index on
    ``(org_id, system_key)``). Re-seeding is a no-op and never raises
    ``tag.duplicate``.
    """
    for key, display in CANONICAL_MEMORY_CHANNELS:
        existing = (
            await session.execute(
                select(Tag.id).where(
                    Tag.kind == TagKind.memory_channel,
                    Tag.system_key == key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            continue
        tag = Tag(
            org_id=org_id,
            kind=TagKind.memory_channel,
            name=display,
            system_key=key,
            status=_CHANNEL_ACTIVE,
        )
        try:
            async with session.begin_nested():
                session.add(tag)
                await session.flush()
        except IntegrityError:
            # A concurrent seed (or a pre-existing same-name channel)
            # already created it: idempotent, swallow and move on.
            continue


async def list_memory_channels(session: AsyncSession, *, org_id: uuid.UUID) -> list[Tag]:
    """Configured channels for the tenant (RLS-scoped). Seeds the
    canonical set first (so a fresh tenant is deterministic) then
    returns only the channels that are usable today: the intrinsically
    usable seeded keys (manual/agent/note) plus any custom channel a
    platform admin created. Seeded-but-not-yet-implemented channels
    (email/telegram) stay in the DB for a future ingest but are filtered
    out of this list/select response (``_channel_configured``)."""
    await ensure_default_memory_channels(session, org_id=org_id)
    rows = await session.execute(
        select(Tag).where(Tag.kind == TagKind.memory_channel).order_by(Tag.name)
    )
    return [t for t in rows.scalars().all() if _channel_configured(t.system_key)]


async def _get_channel(session: AsyncSession, *, tag_id: uuid.UUID) -> Tag:
    tag = (await session.execute(select(Tag).where(Tag.id == tag_id))).scalar_one_or_none()
    if tag is None or tag.kind is not TagKind.memory_channel:
        raise NotFoundError(MessageCode.CHANNEL_NOT_FOUND)
    return tag


async def create_memory_channel(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    system_key: str | None = None,
) -> Tag:
    """Create a custom memory channel (platform-admin only; the gate is
    enforced in the adapter, same as the admin surface). A custom
    channel may be keyless (``system_key`` None) or carry an
    admin-chosen key; the 0042 partial unique index rejects a duplicate
    key as ``tag.duplicate``."""
    tag = Tag(
        org_id=org_id,
        kind=TagKind.memory_channel,
        name=name,
        system_key=system_key,
        status=_CHANNEL_ACTIVE,
    )
    try:
        async with session.begin_nested():
            session.add(tag)
            await session.flush()
    except IntegrityError as exc:
        raise DomainError(MessageCode.TAG_DUPLICATE) from exc
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag.id,
        action="create_memory_channel",
    )
    return tag


async def update_memory_channel(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    tag_id: uuid.UUID,
    name: str | None = None,
    enabled: bool | None = None,
    system_key: str | None = None,
) -> Tag:
    """Rename and/or enable/disable a channel (platform-admin only).

    A seeded (canonical-key) channel may be renamed and disabled, but
    its ``system_key`` is IMMUTABLE: any attempt to change it (to a
    different value) is rejected. ``enabled`` maps to the pre-existing
    tag ``status`` soft-state ('active' / 'archived'); a disabled
    channel is not a valid write/search target. Custom channels are
    fully editable.
    """
    tag = await _get_channel(session, tag_id=tag_id)
    is_seeded = tag.system_key in _CANONICAL_KEYS
    if system_key is not None and system_key != tag.system_key:
        if is_seeded:
            raise DomainError(MessageCode.CHANNEL_KEY_IMMUTABLE)
        tag.system_key = system_key
    if name is not None:
        tag.name = name
    if enabled is not None:
        tag.status = _CHANNEL_ACTIVE if enabled else _CHANNEL_DISABLED
    tag.version += 1
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag.id,
        action="update_memory_channel",
    )
    return tag


async def delete_memory_channel(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    """Delete a custom channel (platform-admin only). A seeded
    (canonical-key) channel is NOT deletable -- disable it instead --
    so historical blobs keep a stable, well-known facet."""
    tag = await _get_channel(session, tag_id=tag_id)
    if tag.system_key in _CANONICAL_KEYS:
        raise DomainError(MessageCode.CHANNEL_SEEDED_UNDELETABLE)
    await session.execute(delete(Tag).where(Tag.id == tag_id))
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="delete_memory_channel",
    )


async def _is_default_tag(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    tag_id: uuid.UUID,
    settings_key: str,
) -> bool:
    """The workspace default ``Personal``/``General`` tag is identified
    by ``organizations.settings[settings_key]`` (idempotent get-or-
    create cache). If the cache is missing — possible when the row was
    seeded by a prior path that skipped the pointer write — fall back to
    the natural-key match used by ``_ensure_default_tag``."""
    org = (
        await session.execute(select(Organization).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if org is not None and org.settings:
        cached = org.settings.get(settings_key)
        if cached is not None and str(cached) == str(tag_id):
            return True
    tag = (await session.execute(select(Tag).where(Tag.id == tag_id))).scalar_one_or_none()
    if tag is None:
        return False
    fallback_name = {
        "default_client_tag_id": _DEFAULT_CLIENT_NAME,
        "default_project_tag_id": _DEFAULT_PROJECT_NAME,
    }.get(settings_key)
    return fallback_name is not None and tag.name == fallback_name


async def _purge_attachment_blobs_for(
    session: AsyncSession,
    *,
    task_ids: Sequence[uuid.UUID],
    note_ids: Sequence[uuid.UUID],
) -> None:
    """Drop the off-DB bytes of every attachment under the given task
    and note subgraphs BEFORE the DB rows get cascade-deleted, so an S3
    backend never orphans objects in the bucket. ``pg``-backend rows
    (bytes inline in ``attachments.data``) have ``storage_key IS NULL``
    and are skipped here (the bytes go with the row). Mirrors the order
    of ``services/attachments.delete_attachment``: object first, then
    row, so a store failure aborts the unit of work."""
    if not task_ids and not note_ids:
        return
    conds = []
    if task_ids:
        conds.append(Attachment.task_id.in_(task_ids))
    if note_ids:
        conds.append(Attachment.note_id.in_(note_ids))
    rows = await session.execute(
        select(Attachment.storage_key).where(
            or_(*conds),
            Attachment.storage_key.is_not(None),
        )
    )
    keys = [k for k in rows.scalars().all() if k is not None]
    if not keys:
        return
    store = get_attachment_store(get_settings())
    for key in keys:
        await store.delete(key)


async def _hold_notes_of_projects(session: AsyncSession, project_ids: Sequence[uuid.UUID]) -> None:
    """Lock the notes of the projects a purge is about to delete, before
    anything of theirs goes: the note before its blobs is the order of a
    rename and of a move, and several notes in the order every writer holds
    them. The purge reads which notes are the projects' after this, so one
    moved elsewhere while this waited is not deleted."""
    await note_lineage.hold_in_order(
        session,
        (
            await session.execute(select(NoteTag.note_id).where(NoteTag.tag_id.in_(project_ids)))
        ).scalars(),
    )


async def _purge_project_subgraph(
    session: AsyncSession,
    *,
    project_tag_id: uuid.UUID,
) -> None:
    """Wipe everything semantically owned by a project (tag of kind
    ``project``): tasks reachable via ``task_tags`` + their CASCADE
    descendants (time entries, comments, attachments, schedules,
    dependencies, handoffs, dispatch requests, agent runs, reminders,
    recurrences, assignees), notes scoped via the project tag in
    ``note_tags`` (migration 0016) + their descendants (turns,
    note-tags, attachments — ``time_entries.note_id``
    is SET NULL by FK so any task-time loses only the back-link), memory
    blobs scoped via ``memory_blobs.project_id`` + their composite-FK
    descendants (blob_sources, memory_blob_tags), and events scoped via
    ``events.project_tag_id`` + their event participants.

    Off-DB attachment blobs are deleted from the store first. The
    project tag row itself is NOT deleted here (the caller does, after
    this returns, so the ProjectProfile CASCADE fires once)."""
    task_ids = list(
        (
            await session.execute(
                select(TaskTag.task_id)
                .join(Tag, Tag.id == TaskTag.tag_id)
                .where(TaskTag.tag_id == project_tag_id)
            )
        )
        .scalars()
        .all()
    )
    note_ids = list(
        (await session.execute(select(NoteTag.note_id).where(NoteTag.tag_id == project_tag_id)))
        .scalars()
        .all()
    )
    await _purge_attachment_blobs_for(session, task_ids=task_ids, note_ids=note_ids)
    # The comments of these tasks and notes go in the cascade below, and a
    # task comment's blobs carry no project scalar, so the scalar sweep at
    # the end would not reach them (docs/adr/0120). By provenance, first.
    from mycelium_core.services import comment_search, note_title_search
    from mycelium_core.services.memory import erase_blobs_for_sources

    comment_sources = await comment_search.sources_of_tasks(session, task_ids)
    if note_ids:
        part_ids = list(
            (await session.execute(select(NotePart.id).where(NotePart.note_id.in_(note_ids))))
            .scalars()
            .all()
        )
        comment_sources += await comment_search.sources_of_parts(session, part_ids)
    # The titles too, by the same rule: what goes is what these notes are the
    # source of, whatever scalar the blob carries (docs/adr/0133).
    title_sources = note_title_search.sources_of_notes(note_ids)
    await erase_blobs_for_sources(session, sources=comment_sources + title_sources)
    if task_ids:
        await session.execute(delete(Task).where(Task.id.in_(task_ids)))
    if note_ids:
        await session.execute(delete(Note).where(Note.id.in_(note_ids)))
    await session.execute(delete(MemoryBlob).where(MemoryBlob.project_id == project_tag_id))
    # Migration 0097: legacy ``events`` table is gone; appointment-tasks
    # are tasks tagged with the project (cascaded through Task above).


async def purge_project(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    """Hard-delete an archived project (kind=``project``) and its full
    subgraph. The project must be archived first (status='archived') so
    a destructive op is always a deliberate two-step (archive → delete);
    the workspace's default ``General`` project is never deletable (a
    workspace must always resolve a default project for orphan-task
    fallback, ``ensure_default_project``). Role: owner — this is
    irreversible and crosses many domains.

    Cascade is split into an explicit subgraph wipe (see
    ``_purge_project_subgraph``) followed by ``DELETE FROM tags WHERE
    id``, which lets the existing FK CASCADEs handle the satellites:
    ``project_profile.tag_id``, every ``task_tags``/``note_tags``/
    ``memory_blob_tags``/``tag_scopes`` row referencing this tag."""
    await require_role(session, org_id, actor_id, Role.owner)
    tag = await get_tag(session, org_id=org_id, tag_id=tag_id)
    if tag.kind is not TagKind.project:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    if tag.status != _TAG_ARCHIVED:
        raise DomainError(MessageCode.TAG_NOT_ARCHIVED, kind="project")
    if await _is_default_tag(
        session, org_id=org_id, tag_id=tag_id, settings_key="default_project_tag_id"
    ):
        raise DomainError(MessageCode.TAG_DEFAULT_PROTECTED, kind="project")
    await _hold_notes_of_projects(session, [tag_id])
    await _purge_project_subgraph(session, project_tag_id=tag_id)
    await session.execute(delete(Tag).where(Tag.id == tag_id))
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="purge_project",
    )


async def _rehome_surviving_notes(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    client_tag_id: uuid.UUID,
) -> None:
    """Re-home the notes that would be left clientless by purging a
    client tag.

    A note carrying ONLY this client (no project) sits in no project
    subgraph, so the project purges never reached it: the ``note_tags``
    CASCADE would leave it with zero client tags, which invariant (b)
    forbids -- a note has exactly one client, projectless or not
    (docs/adr/0021). It falls back to the workspace default client, the
    same perimeter a note created without a project lands on.

    A survivor that still carries a project is pre-invariant (c) drift
    (the project belongs to another client, or its purge left the row
    behind): it follows its project, because the project is the truth.
    Both branches go through the tag_assignment choke point, the only
    module allowed to write a structural junction row; the per-note walk
    is affordable because this is a rare, owner-gated destructive op
    that already loads its subgraphs id by id."""
    # Lazy import: tag_assignment imports this module at import time.
    from mycelium_core.services import tag_assignment

    survivors = list(
        (await session.execute(select(NoteTag.note_id).where(NoteTag.tag_id == client_tag_id)))
        .scalars()
        .all()
    )
    if not survivors:
        return
    carried_project = {
        note_id: project_id
        for note_id, project_id in (
            await session.execute(
                select(NoteTag.note_id, NoteTag.tag_id)
                .join(Tag, Tag.id == NoteTag.tag_id)
                .where(NoteTag.note_id.in_(survivors), Tag.kind == TagKind.project)
            )
        ).all()
    }
    fallback = await ensure_default_client(session, org_id=org_id, actor_id=actor_id)
    for note_id in survivors:
        project_id = carried_project.get(note_id)
        if project_id is None:
            await tag_assignment.set_client(
                session,
                org_id=org_id,
                actor_id=actor_id,
                entity="note",
                entity_id=note_id,
                client_tag_id=fallback,
            )
        else:
            await tag_assignment.move_to_project(
                session,
                org_id=org_id,
                actor_id=actor_id,
                entity="note",
                entity_id=note_id,
                project_tag_id=project_id,
            )


async def _rehome_surviving_tasks(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    client_tag_id: uuid.UUID,
) -> None:
    """Re-home the tasks that would be left clientless by purging a
    client tag. Defence in depth, and the task counterpart of
    ``_rehome_surviving_notes``.

    While invariant (c) holds this set is ALWAYS empty: a task carrying
    this client also carries a project OF this client, and every such
    project subgraph was wiped above, taking the task with it. It is
    non-empty only for a workspace restored from a pre-0086 dump, or
    purged in the window before migration 0086 repaired it -- and there
    the ``task_tags`` CASCADE would strip the survivor's last client, so
    the DEFERRED guard aborts the WHOLE purge at COMMIT with 'task %
    carries 0 client tag(s)'. Soft-deleted tasks are re-homed too: their
    ``tasks`` row still exists, so the guard still checks them.

    A task needs BOTH halves, invariant (a). A survivor that still
    carries a project follows it (the project is the truth, the same
    rule the note path applies); one carrying nothing usable lands on
    the workspace default project, and therefore on the default client,
    which ``ensure_default_project`` guarantees exists (invariant (d)).

    Same transaction as the purge, and through the tag_assignment choke
    point: it is the only module allowed to write a structural junction
    row, and it audit-logs the move for us -- one ``attach_tag`` row per
    re-homed task, as in ``_rehome_surviving_notes``. Discovery is
    set-based (two queries whatever the count); the write is a walk
    because each survivor resolves to its OWN client and only that
    module may write the pair.
    """
    # Lazy import: tag_assignment imports this module at import time.
    from mycelium_core.services import tag_assignment

    survivors = list(
        (await session.execute(select(TaskTag.task_id).where(TaskTag.tag_id == client_tag_id)))
        .scalars()
        .all()
    )
    if not survivors:
        return
    # Joined through project_profile, not just tags: a carried project
    # with no profile row is no project at all here (it has no client to
    # derive -- PROJECT_CLIENT_REQUIRED), and a repair path must not
    # abort the purge over the very drift it exists to absorb. A task
    # carrying two projects (also pre-invariant drift) keeps an arbitrary
    # one; the move below collapses it to exactly one pair either way.
    carried_project = {
        task_id: project_id
        for task_id, project_id in (
            await session.execute(
                select(TaskTag.task_id, TaskTag.tag_id)
                .join(Tag, Tag.id == TaskTag.tag_id)
                .join(ProjectProfile, ProjectProfile.tag_id == TaskTag.tag_id)
                .where(TaskTag.task_id.in_(survivors), Tag.kind == TagKind.project)
            )
        ).all()
    }
    fallback = await ensure_default_project(session, org_id=org_id, actor_id=actor_id)
    for task_id in survivors:
        await tag_assignment.move_to_project(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="task",
            entity_id=task_id,
            project_tag_id=carried_project.get(task_id, fallback),
        )


async def purge_client(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    """Hard-delete an archived client (kind=``client``) and everything
    transitively under it: every project linked via
    ``project_profile.client_tag_id`` is purged (subgraph + tag), every
    event scoped directly to the client (``events.client_tag_id``) is
    deleted, then the client tag itself is deleted (cascading the
    ``client_profile`` row). Notes that carry only this client survive
    the project purges and are re-homed first, see
    ``_rehome_surviving_notes``; ``_rehome_surviving_tasks`` does the
    same for a task the invariant says cannot exist (defence in depth
    for pre-0086 data).

    **Invoices are NOT cascade-deleted.** Invoices are fiscal records:
    if any row references this client we refuse with
    ``CLIENT_HAS_INVOICES`` instead of silently destroying them. The
    operator must reassign or delete the invoices first. Pre-conditions
    mirror ``purge_project``: status=archived, not the workspace default.
    Role: owner."""
    await require_role(session, org_id, actor_id, Role.owner)
    tag = await get_tag(session, org_id=org_id, tag_id=tag_id)
    if tag.kind is not TagKind.client:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    if tag.status != _TAG_ARCHIVED:
        raise DomainError(MessageCode.TAG_NOT_ARCHIVED, kind="client")
    if await _is_default_tag(
        session, org_id=org_id, tag_id=tag_id, settings_key="default_client_tag_id"
    ):
        raise DomainError(MessageCode.TAG_DEFAULT_PROTECTED, kind="client")
    invoice_count = (
        (await session.execute(select(Invoice.id).where(Invoice.client_tag_id == tag_id).limit(50)))
        .scalars()
        .all()
    )
    if invoice_count:
        raise DomainError(MessageCode.CLIENT_HAS_INVOICES, count=len(invoice_count))
    project_ids = list(
        (
            await session.execute(
                select(ProjectProfile.tag_id).where(ProjectProfile.client_tag_id == tag_id)
            )
        )
        .scalars()
        .all()
    )
    if project_ids:
        await _hold_notes_of_projects(session, project_ids)
    for project_tag_id in project_ids:
        await _purge_project_subgraph(session, project_tag_id=project_tag_id)
    if project_ids:
        await session.execute(delete(Tag).where(Tag.id.in_(project_ids)))
    # Migration 0097: legacy ``events.client_tag_id`` is gone; tasks
    # tagged with this client are already removed by the per-project
    # cascade above (task_tags points at the client tag too) -- as long
    # as invariant (c) holds, which is why the task sweep below is
    # defence in depth and the note sweep is load-bearing.
    # Notes carrying only this client are in no project subgraph, so they
    # outlive every purge above: re-home them before the note_tags
    # CASCADE strips their last client tag (invariant (b)).
    await _rehome_surviving_notes(session, org_id=org_id, actor_id=actor_id, client_tag_id=tag_id)
    await _rehome_surviving_tasks(session, org_id=org_id, actor_id=actor_id, client_tag_id=tag_id)
    await session.execute(delete(Tag).where(Tag.id == tag_id))
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="tag",
        entity_id=tag_id,
        action="purge_client",
        diff={"purged_projects": [str(p) for p in project_ids]},
    )


async def resolve_channel_by_key(
    session: AsyncSession, *, org_id: uuid.UUID, channel_key: str
) -> Tag:
    """Resolve a tenant's enabled ``memory_channel`` tag by its stable
    ``system_key`` (RLS scopes ``tags`` to the org, so a foreign org's
    channel is invisible -> not found). A disabled channel is treated
    as absent (not a valid write/search target).

    This is the deterministic resolution entry point integrations and
    note-derived memory write into, so it seeds the canonical channels
    first (idempotent, system action): a fresh tenant that never opened
    the channel list still resolves a canonical ``channel_key`` (e.g.
    ``note``) instead of a spurious CHANNEL_NOT_FOUND. Seeding here does
    NOT make email/telegram appear in the list -- that surface filters
    via ``_channel_configured`` -- it only guarantees the row exists for
    a key lookup."""
    if channel_key in _CANONICAL_KEYS:
        await ensure_default_memory_channels(session, org_id=org_id)
    tag = (
        await session.execute(
            select(Tag).where(
                Tag.kind == TagKind.memory_channel,
                Tag.system_key == channel_key,
            )
        )
    ).scalar_one_or_none()
    if tag is None or tag.status != _CHANNEL_ACTIVE:
        raise NotFoundError(MessageCode.CHANNEL_NOT_FOUND)
    return tag
