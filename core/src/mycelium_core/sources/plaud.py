"""Plaud, read through its MCP server (``https://mcp.plaud.ai/mcp``).

Written against what the server answered for a Plaud 3.0 account between
2026-12-04 and 2026-12-05 (design note 89986f80, measures 2 to 6):

- ``list_files(date_from, date_to)`` answers ``{"type": "list", "data": [...],
  "page", "page_size"}``, newest first, each entry with ``id``, ``name`` and
  ``start_at`` (ISO 8601, UTC);
- ``get_file(file_id)`` answers the recording with ``duration`` (ms),
  ``presigned_url`` (the audio, OGG, valid one hour), a ``source_list`` and a
  ``note_list``. Each block has a ``data_type``, an ``availability``, a
  ``processing_state``, an inline ``data_content`` that is sometimes empty, and
  a ``data_link`` to the same content (a ``.json.gz``, a ``.json`` or a
  ``.md``). Seen empty inline: ``transaction_polish`` and ``mark_memo``, so the
  link is read whenever the inline content is empty;
- transcript blocks (``transaction``, ``transaction_polish``) are JSON lists of
  ``{start_time (ms), content, speaker}``; ``outline`` is ``{start_time,
  topic}``; ``mark_memo`` is ``{timestamp (ms), mark_type, picture_link}``
  with ``processing_state`` "unknown" even when present; the summary
  (``auto_sum_note``) is Markdown with ``plaud://`` links: images and a
  highlight card no tool exposes (removed), and transcript sources with a
  ``start_time`` (turned into a timestamp).

A Plaud 4.0 account exposes another tool set (``list_recordings``,
``get_recording``, ``read_content``, ...). Its arguments are not documented
beyond their names and no account here exposes them, so this adapter refuses
such a server rather than guessing (:class:`SourceUnsupported`); reading it is
a follow-up once one can be measured.
"""

from __future__ import annotations

import datetime
import json
import re
import zlib
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import parse_qs, urlsplit

from mycelium_core.sources import (
    AudioFile,
    Mark,
    Recording,
    RecordingRef,
    Segment,
    SourceError,
    SourceUnsupported,
    ToolSession,
    Topic,
)

_LEGACY = frozenset({"list_files", "get_file"})
_CURRENT = frozenset({"list_recordings", "get_recording", "read_content"})
#: A data block larger than this is refused: the biggest transcript measured
#: was 34 KB inline for a 30-minute recording, so 16 MiB is hours of speech.
MAX_BLOCK_BYTES = 16 * 1024 * 1024
#: ``list_files`` dates are calendar days; a recording at 23:30 UTC on the
#: last day is inside ``date_to`` only if the bound is the day after.
_LIST_DAYS_AHEAD = 1
_MAX_PAGES = 200

_IMAGE_OR_CARD = re.compile(r"\[[^\]]*\]\(plaud://(?:image|highlight-card)[^)]*\)[ \t]*\n*")
_SOURCE_LINK = re.compile(r"\[[^\]]*\]\((plaud://source\?[^)]*)\)")
_ANY_PLAUD_LINK = re.compile(r"\[([^\]]*)\]\(plaud://[^)]*\)")

_AUDIO_TYPES = {
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "wav": "audio/wav",
}


def _iso(raw: Any) -> datetime.datetime:
    if not isinstance(raw, str) or not raw:
        raise SourceError("recording without a start time")
    ts = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.UTC)
    return ts.astimezone(datetime.UTC)


def _gunzip_capped(raw: bytes) -> bytes:
    """Inflate at most ``MAX_BLOCK_BYTES``: a small gzip that inflates to
    gigabytes is refused before it is in memory, not after."""
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = inflater.decompress(raw, MAX_BLOCK_BYTES + 1)
    except zlib.error as exc:
        raise SourceError("a data block is not valid gzip") from exc
    if len(out) > MAX_BLOCK_BYTES or inflater.unconsumed_tail:
        raise SourceError("a data block is larger than the cap once inflated")
    return out


def hms(ms: int) -> str:
    s = max(0, int(ms)) // 1000
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def clean_summary(md: str) -> str:
    """Plaud's summary Markdown without the links no reader can follow: the
    cover image and highlight card go, a transcript source becomes its
    timestamp, any other ``plaud://`` link keeps only its text."""

    def source(m: re.Match[str]) -> str:
        start = parse_qs(urlsplit(m.group(1)).query).get("start_time", [""])[0]
        return f"[{hms(int(start))}]" if start.isdigit() else ""

    out = _IMAGE_OR_CARD.sub("", md)
    out = _SOURCE_LINK.sub(source, out)
    out = _ANY_PLAUD_LINK.sub(lambda m: m.group(1), out)
    return out.strip()


class PlaudAdapter:
    name = "plaud"
    label = "Plaud"

    def check(self, session: ToolSession) -> None:
        names = set(session.tools)
        if _LEGACY <= names:
            return
        if _CURRENT & names:
            raise SourceUnsupported(
                "this Plaud account exposes the Plaud 4.0 tool set, which this "
                "adapter does not read yet"
            )
        raise SourceUnsupported("the server does not expose the Plaud tools")

    async def list_since(
        self, session: ToolSession, since: datetime.datetime | None
    ) -> Sequence[RecordingRef]:
        self.check(session)
        today = datetime.datetime.now(datetime.UTC).date()
        args: dict[str, Any] = {
            "date_to": (today + datetime.timedelta(days=_LIST_DAYS_AHEAD)).isoformat()
        }
        if since is not None:
            args["date_from"] = since.astimezone(datetime.UTC).date().isoformat()
        schema = session.tools.get("list_files", {})
        paged = "page" in (schema.get("properties") or {})
        refs: dict[str, RecordingRef] = {}
        page = 1
        while True:
            body = await session.call("list_files", {**args, "page": page} if paged else args)
            rows = body.get("data") if isinstance(body, dict) else None
            if not isinstance(rows, list):
                raise SourceError("list_files answered without a data list")
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                    continue
                started = _iso(row.get("start_at") or row.get("created_at"))
                if since is not None and started < since:
                    continue
                refs[row["id"]] = RecordingRef(
                    source_id=row["id"], started_at=started, title=row.get("name")
                )
            size = body.get("page_size") if isinstance(body, dict) else None
            if not paged or not isinstance(size, int) or len(rows) < size or page >= _MAX_PAGES:
                break
            page += 1
        return sorted(refs.values(), key=lambda r: (r.started_at, r.source_id))

    async def fetch(self, session: ToolSession, source_id: str) -> Recording:
        self.check(session)
        body = await session.call("get_file", {"file_id": source_id})
        if not isinstance(body, dict) or body.get("id") != source_id:
            raise SourceError("get_file answered another recording or none")
        blocks = {
            b.get("data_type"): b
            for b in [*(body.get("source_list") or []), *(body.get("note_list") or [])]
            if isinstance(b, dict)
        }

        transcript: tuple[Segment, ...] | None = None
        for kind in ("transaction_polish", "transaction"):
            data = await self._block_json(session, blocks.get(kind))
            if isinstance(data, list):
                transcript = tuple(
                    Segment(
                        speaker=str(s.get("speaker") or "").strip(),
                        start_ms=int(s.get("start_time") or 0),
                        text=str(s.get("content") or "").strip(),
                    )
                    for s in data
                    if isinstance(s, dict) and str(s.get("content") or "").strip()
                )
                break

        outline_raw = await self._block_json(session, blocks.get("outline"))
        outline = tuple(
            Topic(start_ms=int(o.get("start_time") or 0), title=str(o.get("topic") or "").strip())
            for o in outline_raw or ()
            if isinstance(o, dict) and str(o.get("topic") or "").strip()
        )
        marks_raw = await self._block_json(session, blocks.get("mark_memo"), any_state=True)
        marks = tuple(
            sorted(
                (
                    Mark(at_ms=int(m["timestamp"]))
                    for m in marks_raw or ()
                    if isinstance(m, dict) and isinstance(m.get("timestamp"), int)
                ),
                key=lambda m: m.at_ms,
            )
        )

        summary: str | None = None
        summary_block = blocks.get("auto_sum_note")
        if summary_block is not None:
            text = await self._block_text(session, summary_block, any_state=True)
            if text is not None and text.strip():
                summary = clean_summary(text)

        audio = None
        url = body.get("presigned_url")
        if isinstance(url, str) and url:
            try:
                ext = urlsplit(url).path.rsplit(".", 1)[-1].lower()
            except ValueError:
                # No cause: the error quotes the link, which is a credential.
                raise SourceError("the audio link is not an address") from None
            audio = AudioFile(
                url=url,
                mime_type=_AUDIO_TYPES.get(ext, "application/octet-stream"),
                extension=ext if ext in _AUDIO_TYPES else "bin",
            )

        name = body.get("name")
        return Recording(
            source_id=source_id,
            title=name if isinstance(name, str) and name.strip() else None,
            started_at=_iso(body.get("start_at") or body.get("created_at")),
            duration_ms=int(body.get("duration") or 0),
            summary_md=summary,
            transcript=transcript,
            outline=outline,
            marks=marks,
            audio=audio,
        )

    async def _block_text(
        self, session: ToolSession, block: Mapping[str, Any] | None, *, any_state: bool = False
    ) -> str | None:
        """The block's content, inline or from its link; None when the source
        does not have it (yet)."""
        if block is None or block.get("availability") != "available":
            return None
        if not any_state and block.get("processing_state") != "completed":
            return None
        inline = block.get("data_content")
        if isinstance(inline, str) and inline:
            return inline
        link = block.get("data_link")
        if not isinstance(link, str) or not link:
            return None
        raw = await session.fetch(link, max_bytes=MAX_BLOCK_BYTES)
        if raw[:2] == b"\x1f\x8b":
            raw = _gunzip_capped(raw)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SourceError("a data block is not UTF-8") from exc

    async def _block_json(
        self, session: ToolSession, block: Mapping[str, Any] | None, *, any_state: bool = False
    ) -> Any:
        text = await self._block_text(session, block, any_state=any_state)
        if text is None:
            return None
        try:
            return json.loads(text)
        except ValueError as exc:
            kind = block.get("data_type") if block else ""
            raise SourceError(f"a {kind} data block is not JSON") from exc


ADAPTER = PlaudAdapter()
