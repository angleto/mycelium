"""The pull sync (docs/adr/0097), against the real engine and a fake recorder.

The recorder is ``_fake_mcp_source_server``: its OAuth half connects exactly as
in production (docs/adr/0095), its MCP half answers in the shapes Plaud's
server was measured to answer, failures included. Every request goes through
the real ``PublicOnlyTransport``; only name resolution and the wire are faked.

Each test that guards a defect names, beside it, the change to the code it was
seen failing against before the code was right.
"""

from __future__ import annotations

import asyncio
import datetime
import uuid

import httpx
import pytest
from _fake_attachment_store import FakeAttachmentStore
from _fake_embedder import FakeEmbedder
from _fake_mcp_auth_server import EVIL_HOST, SERVER_URL
from _fake_mcp_source_server import S3_HOST, FakeMcpSourceServer, FakeRecording
from sqlalchemy import func, select, text, update

from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.ingest_connector import (
    IngestConnector,
    IngestItem,
    IngestKind,
    IngestOutcome,
    RoutingReason,
    RoutingState,
    SyncInterval,
)
from mycelium_core.models.mcp_connection import McpConnection
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.user import User
from mycelium_core.outbound_http import PublicOnlyTransport
from mycelium_core.services import ingest_connectors as connectors
from mycelium_core.services import (
    ingest_routing,
    mcp_connections,
    note_erasure,
    note_parts,
    source_sync,
    source_takeover,
    taxonomy,
)
from mycelium_core.services.auth import signup
from mycelium_core.services.source_session import SourceNetwork
from mycelium_core.sources import RecordingRef

REDIRECT = "https://mycelium.test/api/oauth/mcp/callback"
#: Weeks before today: the listing ends tomorrow, so a recording a test puts
#: ten days after T0 is still in it.
T0 = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=40)).replace(
    hour=9, minute=30, second=0, microsecond=0
)


# --- a person, a connection, a pull connector ------------------------------------


def _http(fake: FakeMcpSourceServer) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=PublicOnlyTransport(fake.transport(), resolve=fake.resolver),
        timeout=5.0,
        follow_redirects=False,
        trust_env=False,
    )


def _net(fake: FakeMcpSourceServer) -> SourceNetwork:
    return SourceNetwork(inner=fake.transport(), resolve=fake.resolver)


class World:
    def __init__(self, fake: FakeMcpSourceServer, org: uuid.UUID, user: uuid.UUID) -> None:
        self.fake = fake
        self.org = org
        self.user = user
        self.connection_id: uuid.UUID
        self.connector_id: uuid.UUID
        #: The zap's notes, by the external_ref it delivered them with.
        self.zapped: dict[str, uuid.UUID] = {}

    def session(self):  # type: ignore[no-untyped-def]
        return tenant_session(str(self.org), str(self.user))

    async def sync(self) -> source_sync.RunReport:
        """Ask, claim, run: what "Sync now" and the worker do."""
        async with self.session() as s:
            await source_sync.request_sync(
                s, org_id=self.org, actor_id=self.user, connector_id=self.connector_id
            )
        claims = [c for c in await source_sync.claim_due() if c.connector_id == self.connector_id]
        assert len(claims) == 1
        return await source_sync.run(claims[0], network=_net(self.fake))

    async def connector(self) -> IngestConnector:
        async with self.session() as s:
            row = await s.get(IngestConnector, self.connector_id)
            assert row is not None
            s.expunge(row)
            return row

    async def item(self, ref: str) -> IngestItem:
        async with self.session() as s:
            row = (
                await s.execute(
                    select(IngestItem).where(
                        IngestItem.connector_id == self.connector_id,
                        IngestItem.external_ref == ref,
                    )
                )
            ).scalar_one()
            s.expunge(row)
            return row

    async def note(self, ref: str) -> tuple[Note, list[NotePart]]:
        item = await self.item(ref)
        async with self.session() as s:
            note = (await s.execute(select(Note).where(Note.id == item.note_id))).scalar_one()
            parts = list(
                (
                    await s.execute(
                        select(NotePart).where(NotePart.note_id == note.id).order_by(NotePart.ord)
                    )
                ).scalars()
            )
            s.expunge_all()
            return note, parts

    async def notes_count(self) -> int:
        async with self.session() as s:
            return int(
                (
                    await s.execute(
                        select(func.count())
                        .select_from(IngestItem)
                        .where(
                            IngestItem.connector_id == self.connector_id,
                            IngestItem.note_id.is_not(None),
                        )
                    )
                ).scalar_one()
            )


async def _world(
    fake: FakeMcpSourceServer | None = None,
    *,
    interval: SyncInterval = SyncInterval.manual,
    zapped: list[str] | None = None,
    timezone: str | None = None,
) -> World:
    """A person, their connection, and a pull connector. With ``zapped``, a
    push connector first delivered those refs, and the pull connector is
    created to take it over."""
    fake = fake or FakeMcpSourceServer()
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="Recordings",
        )
    w = World(fake, r.org_id, r.user_id)
    if timezone is not None:
        async with admin_session() as s:
            await s.execute(update(User).where(User.id == w.user).values(timezone=timezone))
    async with w.session() as s, _http(fake) as http:
        start = await mcp_connections.start_connection(
            s,
            http,
            org_id=w.org,
            actor_id=w.user,
            name="Recorder",
            server_url=SERVER_URL,
            redirect_uri=REDIRECT,
        )
    code, state = fake.consent(start.authorize_url)
    async with _http(fake) as http:
        outcome = await mcp_connections.complete_consent(http, state=state, code=code, error=None)
    assert outcome is mcp_connections.ConsentOutcome.connected
    w.connection_id = start.connection.id
    push_id = None
    if zapped is not None:
        push_id, w.zapped = await _zap_delivered(w, zapped)
    async with w.session() as s:
        row = await connectors.create_pull(
            s,
            org_id=w.org,
            actor_id=w.user,
            name="Recorder",
            adapter="plaud",
            mcp_connection_id=w.connection_id,
            sync_interval=interval,
            takes_over_connector_id=push_id,
        )
        w.connector_id = row.id
    return w


@pytest.fixture
def store() -> FakeAttachmentStore:
    fake = FakeAttachmentStore()
    set_attachment_store_override(lambda: fake)
    return fake


def _talk(n_speakers: int) -> list[tuple[str, int, str]]:
    return [(f"Speaker {i % n_speakers + 1}", i * 4000, f"Line {i}.") for i in range(4)]


def _summary(text: str = "The plan is agreed.") -> str:
    return (
        "[](plaud://image?type=summaryCard&id=x)\n\n"
        f"## Summary\n\n{text} "
        "[source](plaud://source?start_time=65000&end_time=70000)\n\n"
        "[](plaud://highlight-card?id=y)\n"
    )


def _sections(parts: list[NotePart]) -> list[str | None]:
    return [p.title for p in parts]


# --- reading ----------------------------------------------------------------------


async def test_a_recording_becomes_a_voice_note_with_a_part_per_section(
    store: FakeAttachmentStore,
) -> None:
    w = await _world()
    w.fake.add(
        FakeRecording(
            "r1",
            "Budget call",
            T0,
            125_000,
            transcript=_talk(2),
            summary=_summary(),
            marks=[61_000, 5_000],
            outline=[(0, "Opening")],
        )
    )
    report = await w.sync()
    assert (report.outcome.value, report.created) == ("ok", 1)

    note, parts = await w.note("r1")
    assert note.kind.value == "voice"
    assert note.title == "Budget call"
    assert note.audio_seconds == 125
    assert _sections(parts) == [None, "Summary", "Marked moments", "Transcript"]
    header, summary, marks, transcript = (p.body for p in parts)
    assert f"Plaud recording, {T0:%Y-%m-%d} 09:30, 2:05" in header
    # plaud:// images and cards go, a source link becomes its timestamp.
    assert "plaud://" not in summary
    assert "The plan is agreed. [00:01:05]" in summary
    assert marks == "- [00:00:05]\n- [00:01:01]"
    assert "**[00:00:04] Speaker 2:** Line 1." in transcript
    assert "- [00:00:00] Opening" in transcript

    # The audio was streamed into the attachment store and is the note's.
    assert note.audio_ref is not None and note.audio_ref.startswith("attachment:")
    assert [v[0] for v in store.objects.values()] == [w.fake.recordings["r1"].audio]


async def test_every_page_of_the_listing_is_read() -> None:
    w = await _world(FakeMcpSourceServer(page_size=2))
    for i in range(5):
        w.fake.add(
            FakeRecording(f"p{i}", f"Memo {i}", T0 + datetime.timedelta(hours=i), 1000, audio=None)
        )
    report = await w.sync()
    assert report.created == 5
    pages = [a.get("page") for n, a in w.fake.tool_calls if n == "list_files"]
    assert pages == [1, 2, 3]


async def test_blocks_only_behind_a_link_are_downloaded_and_inflated() -> None:
    # Measured: the polished transcript and the marks come with an empty
    # data_content and only a data_link, the transcript gzip-compressed.
    w = await _world()
    w.fake.add(
        FakeRecording(
            "g1", "Linked", T0, 9000, transcript=_talk(1), marks=[1000], inline=False, audio=None
        )
    )
    report = await w.sync()
    assert report.created == 1, report.error
    _, parts = await w.note("g1")
    assert "**[00:00:00] Speaker 1:** Line 0." in parts[-1].body
    assert any(p.endswith("transaction.json.gz") for p in w.fake.downloads)


async def test_a_server_with_only_the_new_tool_set_fails_plainly() -> None:
    w = await _world(FakeMcpSourceServer(tool_set="current"))
    report = await w.sync()
    assert report.outcome.value == "failed"
    assert "Plaud 4.0" in (report.error or "")
    row = await w.connector()
    assert row.last_sync_outcome == "failed" and row.sync_claimed_until is None


# --- re-reading -------------------------------------------------------------------


async def test_a_resync_of_an_unchanged_source_writes_nothing(store: FakeAttachmentStore) -> None:
    # Seen failing first with the fingerprint comparison removed (every
    # section rewritten each run): item and note versions moved.
    w = await _world()
    w.fake.add(FakeRecording("r1", "Call", T0, 60_000, transcript=_talk(2), summary=_summary()))
    await w.sync()
    item_before = await w.item("r1")
    note_before, parts_before = await w.note("r1")

    report = await w.sync()
    assert (report.created, report.updated, report.unchanged) == (0, 0, 1)
    item_after = await w.item("r1")
    note_after, parts_after = await w.note("r1")
    assert item_after.version == item_before.version
    assert note_after.version == note_before.version
    assert [p.version for p in parts_after] == [p.version for p in parts_before]
    assert len(store.objects) == 1
    assert sum(1 for d in w.fake.downloads if d.endswith("audio.ogg")) == 1


async def test_audio_first_then_the_transcript_and_summary_arrive(
    store: FakeAttachmentStore,
) -> None:
    # Seen failing first with the re-check window ignored (items with a
    # missing section never listed again once behind the cursor).
    w = await _world()
    async with w.session() as s:
        await taxonomy.create_tag(
            s, org_id=w.org, actor_id=w.user, kind=TagKind.generic, name="call"
        )
    rec = w.fake.add(FakeRecording("r1", "Late", T0, 60_000))
    await w.sync()
    note, parts = await w.note("r1")
    assert _sections(parts) == [None]
    assert "No transcript yet" in parts[0].body
    assert note.audio_ref is not None
    item = await w.item("r1")
    assert item.pull_state is not None
    assert item.pull_state["missing"] == ["summary", "transcript"]
    assert item.recheck_until is not None

    # The listing no longer shows it (the cursor moved past), the re-check does.
    w.fake.recordings.pop("r1")
    rec.transcript, rec.summary = _talk(2), _summary()
    later = FakeRecording("r2", "Newer", T0 + datetime.timedelta(days=10), 1000, audio=None)
    w.fake.add(later)
    await w.sync()  # moves the cursor ten days on
    assert (await w.connector()).sync_cursor == {"since": later.start.isoformat()}
    w.fake.add(rec)
    report = await w.sync()
    assert report.updated >= 1, report
    note, parts = await w.note("r1")
    assert _sections(parts) == [None, "Summary", "Transcript"]
    assert "No transcript yet" not in parts[0].body
    item = await w.item("r1")
    assert item.pull_state["missing"] == [] and item.recheck_until is None
    # Audio once; the type tag from two speakers, which the workspace has.
    assert sum(1 for d in w.fake.downloads if d.endswith("r1/audio.ogg")) == 1
    async with w.session() as s:
        names = (
            (
                await s.execute(
                    select(Tag.name)
                    .join(NoteTag, NoteTag.tag_id == Tag.id)
                    .where(NoteTag.note_id == note.id)
                )
            )
            .scalars()
            .all()
        )
    assert "call" in names


async def test_a_routing_connector_queues_a_recording_and_waits_for_its_text(
    store: FakeAttachmentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # docs/adr/0107: a recording names no project, so a pull connector with
    # routing on queues every note it creates; the router decides it once the
    # summary and transcript are in, not on the header alone. The router reads
    # only vectors of a calibrated model: the deterministic one borrows the
    # production thresholds.
    set_embedder_override(FakeEmbedder)
    monkeypatch.setitem(
        ingest_routing.CALIBRATIONS,
        FakeEmbedder.model_id,
        ingest_routing.Calibration(
            FakeEmbedder.model_id,
            min_score=ingest_routing.MIN_SCORE,
            min_margin=ingest_routing.MIN_MARGIN,
        ),
    )
    try:
        w = await _world()
        # Off, the default: nothing is queued.
        w.fake.add(FakeRecording("r0", "Before", T0, 60_000, transcript=_talk(1)))
        await w.sync()
        assert (await w.item("r0")).routing_state is None
        connector = await w.connector()
        async with w.session() as s:
            await connectors.update(
                s,
                org_id=w.org,
                actor_id=w.user,
                connector_id=w.connector_id,
                expected_version=int(connector.version),
                routing_enabled=True,
            )
        rec = w.fake.add(FakeRecording("r1", "Late", T0, 60_000))
        await w.sync()
        item = await w.item("r1")
        assert item.routing_state == RoutingState.pending.value
        job = ingest_routing.Due(item.id, w.org, w.connector_id, w.user)
        assert await ingest_routing.route_one(job) is None
        waiting = await w.item("r1")
        assert waiting.routing_state == RoutingState.pending.value
        assert waiting.routing_due_at is not None and waiting.routing_due_at > T0

        rec.transcript, rec.summary = _talk(2), _summary()
        await w.sync()
        async with w.session() as s:
            await s.execute(
                update(IngestItem)
                .where(IngestItem.id == item.id)
                .values(routing_due_at=datetime.datetime.now(datetime.UTC))
            )
        assert await ingest_routing.route_one(job) is RoutingState.kept
        decided = await w.item("r1")
        # A workspace with no project to compare with keeps it, and says so.
        assert decided.routing_reason == RoutingReason.no_candidates.value
    finally:
        set_embedder_override(None)


async def test_no_type_tag_is_created_when_the_workspace_has_none() -> None:
    w = await _world()
    w.fake.add(FakeRecording("r1", "Solo", T0, 1000, transcript=_talk(1), audio=None))
    await w.sync()
    async with w.session() as s:
        made = (
            await s.execute(select(func.count()).select_from(Tag).where(Tag.name == "memo"))
        ).scalar_one()
    assert made == 0
    assert (await w.item("r1")).pull_state["type_tag"] == "memo"


async def test_with_categorisation_off_no_type_tag_is_applied() -> None:
    """The person turned automatic categorisation off: a call stays untagged
    although the workspace has the tag, and nothing is recorded as applied,
    so turning it back on tags the recordings read from then on."""
    w = await _world()
    async with w.session() as s:
        await taxonomy.create_tag(
            s, org_id=w.org, actor_id=w.user, kind=TagKind.generic, name="call"
        )
    row = await w.connector()
    assert row.type_from_speakers is True
    async with w.session() as s:
        await connectors.update(
            s,
            org_id=w.org,
            actor_id=w.user,
            connector_id=w.connector_id,
            expected_version=row.version,
            type_from_speakers=False,
        )
    w.fake.add(FakeRecording("r1", "Call", T0, 1000, transcript=_talk(2), audio=None))
    await w.sync()
    note, _ = await w.note("r1")
    async with w.session() as s:
        names = (
            (
                await s.execute(
                    select(Tag.name)
                    .join(NoteTag, NoteTag.tag_id == Tag.id)
                    .where(NoteTag.note_id == note.id)
                )
            )
            .scalars()
            .all()
        )
    assert "call" not in names
    assert "type_tag" not in (await w.item("r1")).pull_state


async def test_a_persons_edit_to_a_part_survives_a_resync() -> None:
    # Seen failing first with the part-version check removed: the summary
    # the person rewrote was overwritten by the source's new one.
    w = await _world()
    rec = w.fake.add(
        FakeRecording("r1", "Edit", T0, 1000, transcript=_talk(2), summary=_summary(), audio=None)
    )
    await w.sync()
    _, parts = await w.note("r1")
    summary = parts[1]
    async with w.session() as s:
        await note_parts.update_part(
            s,
            org_id=w.org,
            actor_id=w.user,
            part_id=summary.id,
            expected_version=int(summary.version),
            body="My own summary.",
        )
    rec.summary = _summary("A regenerated summary.")
    rec.transcript = [*_talk(2), ("Speaker 1", 99_000, "One more line.")]
    report = await w.sync()
    assert report.updated == 1
    _, parts = await w.note("r1")
    assert parts[1].body == "My own summary."
    assert "One more line." in parts[-1].body
    assert (await w.item("r1")).last_outcome == IngestOutcome.kept_local_edits.value


# --- failures ---------------------------------------------------------------------


async def test_an_expired_link_fails_the_recording_and_a_later_run_reads_it() -> None:
    fake = FakeMcpSourceServer(link_ttl=-1)
    w = await _world(fake)
    w.fake.add(
        FakeRecording("r1", "Expired", T0, 1000, transcript=_talk(1), inline=False, audio=None)
    )
    report = await w.sync()
    assert (report.outcome.value, report.failed, report.created) == ("partial", 1, 0)
    assert "HTTP 403" in (report.error or "")
    assert "X-Amz" not in (report.error or "")  # a presigned URL is a credential
    fake.link_ttl = 3600
    report = await w.sync()
    assert report.created == 1


async def test_a_new_recording_that_failed_is_read_after_the_cursor_passed_it() -> None:
    # Seen failing first with the retry set left out (the cursor moved past a
    # recording no item remembered, and the next listing no longer showed it).
    w = await _world()
    bad = w.fake.add(
        FakeRecording(
            "r1",
            "Unreadable",
            T0,
            1000,
            transcript=_talk(1),
            inline=False,
            link_host=EVIL_HOST,
            audio=None,
        )
    )
    w.fake.add(FakeRecording("r2", "Later", T0 + datetime.timedelta(days=10), 1000, audio=None))
    report = await w.sync()
    assert (report.created, report.failed) == (1, 1)
    cursor = (await w.connector()).sync_cursor
    assert cursor is not None and set(cursor["retry"]) == {"r1"}

    bad.link_host = S3_HOST
    report = await w.sync()
    assert report.created == 1, report
    assert (await w.connector()).sync_cursor == {
        "since": (T0 + datetime.timedelta(days=10)).isoformat()
    }


async def test_a_server_error_is_recorded_and_nothing_is_written() -> None:
    w = await _world()
    w.fake.add(FakeRecording("r1", "Down", T0, 1000, transcript=_talk(1), audio=None))
    w.fake.fail_tools.add("get_file")
    report = await w.sync()
    assert report.outcome.value == "partial"
    assert "get_file failed" in (report.error or "")
    assert await w.notes_count() == 0

    w.fake.fail_tools.clear()
    w.fake.http_status = 500
    report = await w.sync()
    assert report.outcome.value == "failed"
    row = await w.connector()
    assert row.last_sync_outcome == "failed" and row.last_sync_error
    assert row.sync_claimed_until is None


async def test_a_data_link_to_a_private_address_is_refused() -> None:
    # Seen failing first with data links fetched by a plain httpx client:
    # the request reached the private host.
    w = await _world()
    w.fake.add(
        FakeRecording(
            "r1",
            "Evil",
            T0,
            1000,
            transcript=_talk(1),
            inline=False,
            link_host=EVIL_HOST,
            audio=None,
        )
    )
    report = await w.sync()
    assert report.failed == 1
    assert "refused" in (report.error or "")
    assert not [r for r in w.fake.requests if r[1] == EVIL_HOST]


@pytest.mark.parametrize("link", ["audio_link", "data_link"])
@pytest.mark.parametrize(
    "address",
    [
        "https://[::g]/a.ogg",
        "https://[::1/a.ogg",
        f"https://{S3_HOST}:abc/a.ogg",
        f"https://{S3_HOST}:99999/a.ogg",
        "https://xn--ls8h.example/a.ogg",
    ],
)
async def test_a_link_that_is_no_address_is_refused_as_a_link(
    store: FakeAttachmentStore, link: str, address: str
) -> None:
    # Seen failing on d87ee7608: the connector told the person "internal
    # error" with the name of an exception (ValueError, InvalidURL,
    # InvalidCodepoint, ExceptionGroup).
    w = await _world()
    w.fake.add(
        FakeRecording(
            "r1", "Linked", T0, 1000, transcript=_talk(1), inline=False, **{link: address}
        )
    )
    report = await w.sync()
    assert report.failed == 1
    told = report.error or ""
    assert "internal error" not in told
    assert "link was refused" in told or "link is not an address" in told
    # A presigned address is a credential.
    assert address not in told and "xn--" not in told and S3_HOST not in told
    assert "/a.ogg" not in w.fake.downloads


async def test_the_servers_bearer_never_travels_to_the_storage_host(
    store: FakeAttachmentStore,
) -> None:
    # The fake storage answers 400 to a request carrying Authorization.
    w = await _world()
    w.fake.add(FakeRecording("r1", "Linked", T0, 1000, transcript=_talk(1), inline=False))
    report = await w.sync()
    assert report.created == 1, report.error


# --- one sync per connector -------------------------------------------------------


async def test_one_sync_per_connector_under_concurrency() -> None:
    # Seen failing first with the lease condition dropped from the claim:
    # the second claim took a connector the first was running.
    w = await _world()
    async with w.session() as s:
        await source_sync.request_sync(
            s, org_id=w.org, actor_id=w.user, connector_id=w.connector_id
        )
    a, b = await asyncio.gather(source_sync.claim_due(), source_sync.claim_due())
    mine = [c for c in [*a, *b] if c.connector_id == w.connector_id]
    assert len(mine) == 1

    # Asked again while it runs: answered with the running one, not queued.
    async with w.session() as s:
        state = await source_sync.request_sync(
            s, org_id=w.org, actor_id=w.user, connector_id=w.connector_id
        )
    assert state.running and state.since == mine[0].started_at
    assert [c for c in await source_sync.claim_due() if c.connector_id == w.connector_id] == []
    # Due again while it runs (a long run past its next time): still one.
    async with w.session() as s:
        await s.execute(
            update(IngestConnector)
            .where(IngestConnector.id == w.connector_id)
            .values(next_sync_at=text("now() - interval '1 second'"))
        )
    assert [c for c in await source_sync.claim_due() if c.connector_id == w.connector_id] == []

    # A run that died is taken over once its lease ends.
    async with w.session() as s:
        await s.execute(
            update(IngestConnector)
            .where(IngestConnector.id == w.connector_id)
            .values(
                sync_claimed_until=text("now() - interval '1 second'"),
                sync_requested_at=text("now()"),
            )
        )
    again = [c for c in await source_sync.claim_due() if c.connector_id == w.connector_id]
    assert len(again) == 1
    report = await source_sync.run(again[0], network=_net(w.fake))
    assert report.outcome.value == "ok"
    # The dead run's lease is gone: finishing it records nothing.
    await source_sync._finish(mine[0], source_sync.RunReport(outcome=report.outcome))
    assert (await w.connector()).sync_started_at is None


async def test_a_due_hourly_connector_is_claimed_without_asking() -> None:
    w = await _world(interval=SyncInterval.hourly)
    await w.sync()  # the first, queued at creation
    row = await w.connector()
    assert row.next_sync_at is not None and row.next_sync_at > row.last_sync_at
    assert [c for c in await source_sync.claim_due() if c.connector_id == w.connector_id] == []
    async with w.session() as s:
        await s.execute(
            update(IngestConnector)
            .where(IngestConnector.id == w.connector_id)
            .values(next_sync_at=text("now() - interval '1 second'"))
        )
    assert [c for c in await source_sync.claim_due() if c.connector_id == w.connector_id]


@pytest.mark.parametrize(
    ("value", "minutes"),
    [
        ("15m", 15),
        ("30m", 30),
        ("hourly", 60),
        ("3h", 180),
        ("6h", 360),
        ("12h", 720),
        ("daily", 1440),
    ],
)
async def test_every_preset_interval_is_stored_and_sets_the_next_read(
    value: str, minutes: int
) -> None:
    """Each preset of "Reads on its own" is a value the database accepts, and
    the next read is that far from the edit."""
    w = await _world()
    row = await w.connector()
    async with w.session() as s:
        before = datetime.datetime.now(datetime.UTC)
        await connectors.update(
            s,
            org_id=w.org,
            actor_id=w.user,
            connector_id=w.connector_id,
            expected_version=row.version,
            sync_interval=SyncInterval(value),
        )
    row = await w.connector()
    assert row.sync_interval == value
    assert row.next_sync_at is not None
    delta = row.next_sync_at - before
    assert (
        datetime.timedelta(minutes=minutes)
        <= delta
        < datetime.timedelta(minutes=minutes, seconds=30)
    )


# --- configuration ------------------------------------------------------------------


async def test_a_pull_connector_has_no_key_to_rotate_and_reads_notes_only() -> None:
    w = await _world()
    row = await w.connector()
    assert row.mode == "pull" and row.key_hash is None and row.expires_at is None
    async with w.session() as s:
        with pytest.raises(UnprocessableError) as err:
            await connectors.rotate(s, org_id=w.org, actor_id=w.user, connector_id=w.connector_id)
    assert err.value.code is MessageCode.INGEST_CONNECTOR_NOT_PUSH
    async with w.session() as s:
        with pytest.raises(UnprocessableError):
            await connectors.update(
                s,
                org_id=w.org,
                actor_id=w.user,
                connector_id=w.connector_id,
                expected_version=int(row.version),
                accepted_kinds=["note", "task"],
            )


async def test_a_revoked_pull_connector_is_not_synced() -> None:
    w = await _world()
    async with w.session() as s:
        await connectors.revoke(s, org_id=w.org, actor_id=w.user, connector_id=w.connector_id)
    async with w.session() as s:
        with pytest.raises(ConflictError):
            await source_sync.request_sync(
                s, org_id=w.org, actor_id=w.user, connector_id=w.connector_id
            )
    assert [c for c in await source_sync.claim_due() if c.connector_id == w.connector_id] == []


async def test_a_pull_connector_needs_an_active_connection_of_ones_own() -> None:
    w = await _world()
    other = await _world(w.fake)
    async with other.session() as s:
        with pytest.raises(UnprocessableError) as err:
            await connectors.create_pull(
                s,
                org_id=other.org,
                actor_id=other.user,
                name="Not mine",
                adapter="plaud",
                mcp_connection_id=w.connection_id,
                sync_interval=SyncInterval.manual,
            )
    assert err.value.code is MessageCode.INGEST_SOURCE_NOT_ACTIVE
    async with w.session() as s:
        with pytest.raises(UnprocessableError) as err:
            await connectors.create_pull(
                s,
                org_id=w.org,
                actor_id=w.user,
                name="Unknown",
                adapter="nope",
                mcp_connection_id=w.connection_id,
                sync_interval=SyncInterval.manual,
            )
    assert err.value.code is MessageCode.INGEST_ADAPTER_UNKNOWN


# --- switching from a zap: takeover -------------------------------------------------


async def _zap_delivered(w: World, refs: list[str]) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    async with w.session() as s:
        made = await connectors.create(
            s, org_id=w.org, actor_id=w.user, name="Recorder via Zapier", source="zapier"
        )
        push_id, raw = made.connector.id, made.raw
    princ = await connectors.authenticate(raw)
    assert princ is not None
    notes: dict[str, uuid.UUID] = {}
    for ref in refs:
        async with tenant_session(
            str(w.org),
            str(w.user),
            actor_kind="ingest_connector",
            actor_subject_id=str(push_id),
        ) as s:
            connector = await connectors.load_connector(s, principal=princ)
            res = await connectors.deliver(
                s,
                connector=connector,
                delivery=connectors.Delivery(
                    kind=IngestKind.note, external_ref=ref, title="Zapped", text="From the zap."
                ),
            )
            assert res.target_id is not None
            notes[ref] = res.target_id
    return push_id, notes


async def _org_notes(w: World) -> int:
    async with w.session() as s:
        return int(
            (
                await s.execute(
                    select(func.count()).select_from(Note).where(Note.deleted_at.is_(None))
                )
            ).scalar_one()
        )


async def test_a_pull_connector_taking_over_a_zap_binds_its_notes_before_writing(
    store: FakeAttachmentStore,
) -> None:
    # Seen failing with the binding in ``_sync`` removed: the first sync wrote
    # r1 and r2 a second time (created == 4, the org gained four notes).
    fake = FakeMcpSourceServer()
    second = T0 + datetime.timedelta(hours=3)
    fake.add(FakeRecording("r1", "One", T0, 60_000, transcript=_talk(2), summary=_summary()))
    fake.add(FakeRecording("r2", "Two", second, 60_000, transcript=_talk(3), summary=_summary()))
    # Two recordings a second apart: a zap item between them is ambiguous.
    fake.add(FakeRecording("r3", "Three", T0 + datetime.timedelta(days=2), 1000, audio=None))
    fake.add(
        FakeRecording("r4", "Four", T0 + datetime.timedelta(days=2, seconds=1), 1000, audio=None)
    )
    epoch = str(int(T0.timestamp()))
    iso = second.isoformat().replace("+00:00", "Z")
    near_both = (T0 + datetime.timedelta(days=2, milliseconds=500)).isoformat()
    gone = "plaud:1999-01-01T00:00:00Z"
    w = await _world(fake, zapped=[f"plaud:{epoch}", f"plaud:{iso}", f"plaud:{near_both}", gone])
    before = await _org_notes(w)

    report = await w.sync()

    assert report.takeover is not None
    assert sorted(b.source_id for b in report.takeover.bind) == ["r1", "r2"]
    assert report.takeover.ambiguous == [f"plaud:{near_both}"]
    assert report.takeover.unmatched == [gone]
    # r3 and r4 are new; r1 and r2 are the zap's notes, given their audio.
    assert report.created == 2, report
    assert await _org_notes(w) == before + 2
    for ref, zap_ref in (("r1", f"plaud:{epoch}"), ("r2", f"plaud:{iso}")):
        note, parts = await w.note(ref)
        assert note.id == w.zapped[zap_ref]
        assert note.audio_ref is not None
        # Nothing is written over or beside the delivered text.
        assert [p.body for p in parts] == ["From the zap."]
    counts = (await w.connector()).last_sync_counts
    assert counts is not None
    assert counts["adopted"] == 2 and counts["not_adopted"] == 2

    again = await w.sync()
    assert again.takeover is not None and again.takeover.bind == []
    assert again.created == 0
    assert await _org_notes(w) == before + 2


async def test_a_section_the_source_changes_after_a_takeover_is_added_as_a_part(
    store: FakeAttachmentStore,
) -> None:
    fake = FakeMcpSourceServer()
    fake.add(FakeRecording("r1", "One", T0, 60_000, transcript=_talk(2), summary=_summary()))
    w = await _world(fake, zapped=[f"plaud:{int(T0.timestamp())}"])
    await w.sync()
    fake.recordings["r1"] = FakeRecording(
        "r1", "One", T0, 60_000, transcript=_talk(2), summary=_summary("A new plan.")
    )
    report = await w.sync()
    assert report.updated == 1, report
    _note, parts = await w.note("r1")
    assert parts[0].body == "From the zap."
    assert any("A new plan." in (p.body or "") for p in parts[1:])


async def _erase(w: World, note_id: uuid.UUID) -> None:
    async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
        await note_erasure.gdpr_erase_note(s, org_id=w.org, actor_id=w.user, note_id=note_id)


async def test_an_erased_recording_is_not_pulled_again(store: FakeAttachmentStore) -> None:
    """docs/adr/0106. Seen failing without the tombstone: the next sync found
    the reference with no note and wrote the recording again as a new one."""
    w = await _world()
    w.fake.add(FakeRecording("r1", "Call", T0, 60_000, transcript=_talk(2), summary=_summary()))
    await w.sync()
    note, _parts = await w.note("r1")
    await _erase(w, note.id)
    item = await w.item("r1")
    assert item.last_outcome == IngestOutcome.erased.value
    assert (item.note_id, item.payload_sha256, item.response_snapshot) == (None, b"", {})
    assert (item.pull_state, item.target_version, item.recheck_until) == (None, None, None)

    w.fake.recordings["r1"] = FakeRecording(
        "r1", "Call", T0, 60_000, transcript=_talk(2), summary=_summary("A new plan.")
    )
    report = await w.sync()
    assert (report.created, report.updated, report.failed) == (0, 0, 0), report
    assert await _org_notes(w) == 0
    after = await w.item("r1")
    assert (after.version, after.payload_sha256, after.pull_state) == (item.version, b"", None)


async def test_a_takeover_does_not_bring_back_a_zapped_note_that_was_erased(
    store: FakeAttachmentStore,
) -> None:
    """The zap's reference of an erased note binds the recording to a
    tombstone of the pull connector, which then writes nothing from it."""
    fake = FakeMcpSourceServer()
    fake.add(FakeRecording("r1", "One", T0, 60_000, transcript=_talk(2), summary=_summary()))
    zap_ref = f"plaud:{int(T0.timestamp())}"
    w = await _world(fake, zapped=[zap_ref])
    await _erase(w, w.zapped[zap_ref])

    report = await w.sync()
    assert report.takeover is not None
    assert [b.source_id for b in report.takeover.bind] == ["r1"]
    assert report.created == 0, report
    assert await _org_notes(w) == 0
    assert (await w.item("r1")).last_outcome == IngestOutcome.erased.value


async def test_only_ones_own_live_push_connector_can_be_taken_over() -> None:
    w = await _world(zapped=[])
    other = await _world(w.fake)

    async def create(world: World, takes_over: uuid.UUID) -> None:
        async with world.session() as s:
            await connectors.create_pull(
                s,
                org_id=world.org,
                actor_id=world.user,
                name="Again",
                adapter="plaud",
                mcp_connection_id=world.connection_id,
                sync_interval=SyncInterval.manual,
                takes_over_connector_id=takes_over,
            )

    async with w.session() as s:
        push_id = (
            await s.execute(
                select(IngestConnector.id).where(
                    IngestConnector.org_id == w.org, IngestConnector.mode == "push"
                )
            )
        ).scalar_one()
    cases = [
        (other, push_id),  # another workspace's connector
        (w, w.connector_id),  # a pull connector
        (w, uuid.uuid4()),  # none at all
    ]
    for world, target in cases:
        with pytest.raises(UnprocessableError) as err:
            await create(world, target)
        assert err.value.code is MessageCode.INGEST_TAKEOVER_INVALID
    async with w.session() as s:
        await connectors.revoke(s, org_id=w.org, actor_id=w.user, connector_id=push_id)
    with pytest.raises(UnprocessableError) as err:
        await create(w, push_id)
    assert err.value.code is MessageCode.INGEST_TAKEOVER_INVALID


def test_a_delivered_start_time_is_read_in_every_form_the_zap_used() -> None:
    parse_start = source_takeover.parse_start
    at = datetime.datetime(2026, 12, 4, 9, 30, tzinfo=datetime.UTC)
    assert parse_start("1796376600") == at
    assert parse_start("1796376600000") == at
    assert parse_start("2026-12-04T09:30:00Z") == at
    assert parse_start("2026-12-04T10:30:00+01:00") == at
    assert parse_start("yesterday") is None


# --- a zap that wrote the local wall clock -------------------------------------------

_ROME = __import__("zoneinfo").ZoneInfo("Europe/Rome")


def _ref(source_id: str, iso: str) -> RecordingRef:
    return RecordingRef(source_id, datetime.datetime.fromisoformat(iso), None)


def _plan(delivered: list[str], refs: list[RecordingRef], tz: datetime.tzinfo = _ROME):
    return source_takeover.plan(
        [(d, uuid.uuid4()) for d in delivered],
        refs,
        prefix="plaud:",
        known_source_ids=set(),
        bound_notes=set(),
        tz=tz,
    )


def test_a_zap_that_wrote_the_local_wall_clock_as_utc_is_bound() -> None:
    # The shape measured on production (2026-12-05): Plaud lists 12:11:57Z, the
    # zap delivered 13:11:57Z, the wall clock in Rome. Seen failing against the
    # UTC-only reading: nothing bound, the item reported unmatched.
    refs = [_ref("r1", "2026-12-04T12:11:57+00:00"), _ref("r2", "2026-12-04T17:17:19+00:00")]
    out = _plan(["plaud:2026-12-04T13:11:57Z", "plaud:2026-12-04T18:17:19Z"], refs)
    assert sorted(b.source_id for b in out.bind) == ["r1", "r2"]
    assert out.unmatched == [] and out.ambiguous == []


def test_the_wall_clock_is_read_with_the_offset_of_its_own_day() -> None:
    # Summer time: Rome is two hours ahead, not one. A fixed offset learnt in
    # December would miss it.
    out = _plan(["plaud:2026-07-04T12:00:00Z"], [_ref("r1", "2026-07-04T10:00:00+00:00")])
    assert [b.source_id for b in out.bind] == ["r1"]
    # 02:30 on the night summer time ends happens twice in Rome: both readings
    # are tried, and one recording at either is bound.
    out = _plan(["plaud:2026-10-25T02:30:00Z"], [_ref("r1", "2026-10-25T01:30:00+00:00")])
    assert [b.source_id for b in out.bind] == ["r1"]
    out = _plan(["plaud:2026-10-25T02:30:00Z"], [_ref("r1", "2026-10-25T00:30:00+00:00")])
    assert [b.source_id for b in out.bind] == ["r1"]


def test_two_recordings_one_per_reading_are_ambiguous_and_nothing_is_bound() -> None:
    refs = [_ref("utc", "2026-12-04T13:11:57+00:00"), _ref("wall", "2026-12-04T12:11:57+00:00")]
    out = _plan(["plaud:2026-12-04T13:11:57Z"], refs)
    assert out.bind == [] and out.ambiguous == ["plaud:2026-12-04T13:11:57Z"]
    # Both folds of the repeated hour, each its own recording: ambiguous too.
    refs = [_ref("a", "2026-10-25T00:30:00+00:00"), _ref("b", "2026-10-25T01:30:00+00:00")]
    out = _plan(["plaud:2026-10-25T02:30:00Z"], refs)
    assert out.bind == [] and out.ambiguous == ["plaud:2026-10-25T02:30:00Z"]


def test_an_explicit_offset_an_epoch_or_a_person_without_timezone_is_read_once() -> None:
    wall_only = [_ref("r1", "2026-12-04T12:11:57+00:00")]
    # The offset is written: it is taken at its word, not read as Rome's clock.
    assert _plan(["plaud:2026-12-04T13:11:57+02:00"], wall_only).bind == []
    epoch = str(int(datetime.datetime(2026, 12, 4, 13, 11, 57, tzinfo=datetime.UTC).timestamp()))
    assert _plan([f"plaud:{epoch}"], wall_only).bind == []
    assert _plan(["plaud:2026-12-04T13:11:57Z"], wall_only, tz=datetime.UTC).bind == []


async def test_the_takeover_reads_the_zaps_time_in_the_acting_persons_timezone(
    store: FakeAttachmentStore,
) -> None:
    # End to end with the person's stored timezone: seen failing against the
    # UTC-only reading (the zap's note was not adopted, a second note written).
    fake = FakeMcpSourceServer()
    fake.add(FakeRecording("r1", "One", T0, 60_000, transcript=_talk(2), summary=_summary()))
    wall = T0.astimezone(_ROME).replace(tzinfo=None).isoformat() + "Z"
    w = await _world(fake, zapped=[f"plaud:{wall}"], timezone="Europe/Rome")
    before = await _org_notes(w)
    report = await w.sync()
    assert report.takeover is not None
    assert [b.source_id for b in report.takeover.bind] == ["r1"]
    assert report.created == 0
    assert await _org_notes(w) == before
    note, _parts = await w.note("r1")
    assert note.id == w.zapped[f"plaud:{wall}"]


async def _tally(w: World) -> tuple[int, int, list[str]] | None:
    """(adopted, not_adopted, the external refs of the notes left)."""
    async with w.session() as s:
        row = await s.get(IngestConnector, w.connector_id)
        assert row is not None
        t = (await source_takeover.tallies(s, [row])).get(row.id)
    if t is None:
        return None
    return t.adopted, t.not_adopted, [x.external_ref for x in t.leftovers]


async def test_the_takeover_tally_survives_the_next_run_and_a_revoked_zap(
    store: FakeAttachmentStore,
) -> None:
    # Seen on production: the second run overwrote last_sync_counts, and the
    # person never saw what the first one bound. The tally is read from the
    # items. The replaced connector is revoked first, as the person did: its
    # deliveries are still bound and still counted.
    fake = FakeMcpSourceServer()
    fake.add(FakeRecording("r1", "One", T0, 60_000, transcript=_talk(2), summary=_summary()))
    gone = "plaud:1999-01-01T00:00:00Z"
    w = await _world(fake, zapped=[f"plaud:{int(T0.timestamp())}", gone])
    async with w.session() as s:
        push_id = (await w.connector()).takes_over_connector_id
        assert push_id is not None
        await connectors.revoke(s, org_id=w.org, actor_id=w.user, connector_id=push_id)
    assert await _tally(w) == (0, 2, [f"plaud:{int(T0.timestamp())}", gone])

    first = await w.sync()
    assert first.takeover is not None and len(first.takeover.bind) == 1
    assert await _tally(w) == (1, 1, [gone])
    await w.sync()
    counts = (await w.connector()).last_sync_counts or {}
    assert counts.get("adopted", 0) == 0  # the run's own counter moved on
    assert await _tally(w) == (1, 1, [gone])


async def test_a_pull_connector_without_a_takeover_has_no_tally() -> None:
    w = await _world()
    assert await _tally(w) is None


# --- deleting a revoked connector ------------------------------------------------------


async def _push_of(w: World) -> uuid.UUID:
    async with w.session() as s:
        return (
            await s.execute(
                select(IngestConnector.id).where(
                    IngestConnector.org_id == w.org, IngestConnector.mode == "push"
                )
            )
        ).scalar_one()


async def test_only_a_revoked_connector_is_deleted_and_what_it_delivered_stays() -> None:
    w = await _world(zapped=["plaud:1999-01-01T00:00:00Z"])
    push_id = await _push_of(w)
    [note_id] = w.zapped.values()
    async with w.session() as s:
        with pytest.raises(ConflictError) as err:
            await connectors.delete_revoked(s, org_id=w.org, actor_id=w.user, connector_id=push_id)
    assert err.value.code is MessageCode.INGEST_CONNECTOR_NOT_REVOKED
    async with w.session() as s:
        await connectors.revoke(s, org_id=w.org, actor_id=w.user, connector_id=push_id)
    async with w.session() as s:
        await connectors.delete_revoked(s, org_id=w.org, actor_id=w.user, connector_id=push_id)
    async with w.session() as s:
        assert await s.get(IngestConnector, push_id) is None
        items = await s.execute(select(IngestItem).where(IngestItem.connector_id == push_id))
        assert items.first() is None
        note = await s.get(Note, note_id)
        assert note is not None and note.deleted_at is None

    # Another workspace's connector is not found, revoked or not.
    other = await _world(w.fake, zapped=[])
    other_push = await _push_of(other)
    async with other.session() as s:
        await connectors.revoke(s, org_id=other.org, actor_id=other.user, connector_id=other_push)
    async with w.session() as s:
        with pytest.raises(NotFoundError):
            await connectors.delete_revoked(
                s, org_id=w.org, actor_id=w.user, connector_id=other_push
            )


async def test_deleting_the_replaced_connector_ends_the_takeover_and_keeps_what_it_bound(
    store: FakeAttachmentStore,
) -> None:
    # Deleting is allowed with deliveries still unbound: one whose recording
    # is gone never binds, and refusing would leave a row nobody can remove.
    fake = FakeMcpSourceServer()
    fake.add(FakeRecording("r1", "One", T0, 60_000, transcript=_talk(2), summary=_summary()))
    bound = f"plaud:{int(T0.timestamp())}"
    w = await _world(fake, zapped=[bound, "plaud:1999-01-01T00:00:00Z"])
    await w.sync()
    assert await _tally(w) == (1, 1, ["plaud:1999-01-01T00:00:00Z"])
    push_id = await _push_of(w)
    async with w.session() as s:
        await connectors.revoke(s, org_id=w.org, actor_id=w.user, connector_id=push_id)
    async with w.session() as s:
        await connectors.delete_revoked(s, org_id=w.org, actor_id=w.user, connector_id=push_id)

    assert (await w.connector()).takes_over_connector_id is None
    assert await _tally(w) is None
    note, _parts = await w.note("r1")
    assert note.id == w.zapped[bound]
    again = await w.sync()
    assert again.takeover is None and again.created == 0, again


async def test_a_disconnected_connection_is_deleted_once_nothing_live_reads_through_it() -> None:
    """A connection in "External sources" is deleted only after Disconnect,
    and not while a live pull connector reads through it: that connector
    would be left reading from nothing. Revoked, the connector keeps its row
    and loses the reference; the notes it wrote stay."""
    w = await _world()
    w.fake.add(FakeRecording("r1", "Kept", T0, 1000, transcript=_talk(1), audio=None))
    await w.sync()
    note, _ = await w.note("r1")
    async with w.session() as s:
        with pytest.raises(ConflictError) as err:
            await mcp_connections.delete_disconnected(
                s, org_id=w.org, actor_id=w.user, connection_id=w.connection_id
            )
    assert err.value.code is MessageCode.MCP_CONNECTION_NOT_DISCONNECTED
    async with w.session() as s, _http(w.fake) as http:
        await mcp_connections.disconnect(
            s, http, org_id=w.org, actor_id=w.user, connection_id=w.connection_id
        )
    async with w.session() as s:
        with pytest.raises(ConflictError) as err:
            await mcp_connections.delete_disconnected(
                s, org_id=w.org, actor_id=w.user, connection_id=w.connection_id
            )
    assert err.value.code is MessageCode.MCP_CONNECTION_IN_USE
    assert err.value.params == {"names": "Recorder"}

    async with w.session() as s:
        await connectors.revoke(s, org_id=w.org, actor_id=w.user, connector_id=w.connector_id)
    async with w.session() as s:
        await mcp_connections.delete_disconnected(
            s, org_id=w.org, actor_id=w.user, connection_id=w.connection_id
        )
    async with w.session() as s:
        assert await s.get(McpConnection, w.connection_id) is None
        row = await s.get(IngestConnector, w.connector_id)
        assert row is not None and row.mcp_connection_id is None
        kept = await s.get(Note, note.id)
        assert kept is not None and kept.deleted_at is None

    # Another person's connection is not found, disconnected or not.
    other = await _world(w.fake)
    async with other.session() as s, _http(w.fake) as http:
        await mcp_connections.disconnect(
            s, http, org_id=other.org, actor_id=other.user, connection_id=other.connection_id
        )
    async with w.session() as s:
        with pytest.raises(NotFoundError):
            await mcp_connections.delete_disconnected(
                s, org_id=w.org, actor_id=w.user, connection_id=other.connection_id
            )
