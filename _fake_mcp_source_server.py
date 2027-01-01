"""A recorder's MCP server, as an httpx transport (docs/adr/0097).

Used by the tests of the pull sync. It extends ``_fake_mcp_auth_server`` (the
OAuth half: a connection is made against it exactly as in production) with the
MCP half a source adapter reads, shaped as Plaud's server answered on
2026-12-04/05 (design note 89986f80). Every value here is synthetic.

What it honours, because the adapter depends on it:

- the streamable HTTP transport: ``initialize`` answers with an
  ``Mcp-Session-Id`` that every later request must carry; a request without a
  live access token answers 401, as the real server does;
- ``tools/list`` offers either the legacy tool set (``list_files``,
  ``get_file``, ...) or the Plaud 4.0 one (``list_recordings``, ...);
- ``list_files(date_from, date_to, page)`` filters by calendar day, answers
  newest first, ``page_size`` per page;
- ``get_file(file_id)`` answers presigned URLs on a storage host: the audio,
  and a ``data_link`` per block, a gzip for transcripts. A block's inline
  ``data_content`` is empty when :attr:`FakeRecording.inline` is False, as
  measured for the polished transcript and the marks;
- a presigned URL past its expiry answers 403 (S3's ``AccessDenied``);
- ``fail_tools`` makes a tool answer an MCP error result, ``http_status``
  makes the MCP endpoint answer that status: a server error.

Data links on ``evil.example.com`` resolve to a private address: the transport
must refuse them before a byte leaves.
"""

from __future__ import annotations

import datetime
import gzip
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from _fake_mcp_auth_server import _ADDRESSES, EVIL_HOST, MCP_HOST, FakeMcpAuthServer

S3_HOST = "recorder-content.s3.example.com"
_ADDRESSES.setdefault(S3_HOST, ["52.216.1.30"])

LEGACY_TOOLS = ("list_files", "get_file", "get_note", "get_transcript", "get_current_user")
CURRENT_TOOLS = ("list_recordings", "get_recording", "read_content", "get_current_user")


@dataclass
class FakeRecording:
    id: str
    name: str
    start: datetime.datetime
    duration_ms: int
    #: [(speaker, start_ms, text)]; None: not transcribed yet.
    transcript: list[tuple[str, int, str]] | None = None
    summary: str | None = None
    marks: list[int] = field(default_factory=list)
    outline: list[tuple[int, str]] = field(default_factory=list)
    audio: bytes | None = b"OggS" + b"\x00" * 4096
    #: False: blocks carry an empty ``data_content`` and only a link.
    inline: bool = True
    #: Where the data links point (the storage host, or another one).
    link_host: str = S3_HOST
    #: The address answered for the data links or the audio, whatever it is,
    #: in place of the presigned one.
    data_link: str | None = None
    audio_link: str | None = None


class FakeMcpSourceServer(FakeMcpAuthServer):
    def __init__(
        self,
        *,
        tool_set: str = "legacy",
        page_size: int = 2,
        link_ttl: float = 3600.0,
        **kw: Any,
    ) -> None:
        super().__init__(**kw)
        self.tool_set = tool_set
        self.page_size = page_size
        #: Seconds a presigned URL is valid; 0 makes every link expired.
        self.link_ttl = link_ttl
        self.recordings: dict[str, FakeRecording] = {}
        self.sessions: set[str] = set()
        self.fail_tools: set[str] = set()
        self.http_status: int | None = None
        self.blobs: dict[str, tuple[bytes, float]] = {}
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []
        self.downloads: list[str] = []

    def add(self, rec: FakeRecording) -> FakeRecording:
        self.recordings[rec.id] = rec
        return rec

    # --- routing --------------------------------------------------------------

    async def _route(self, request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host", "")
        if host in (S3_HOST, EVIL_HOST):
            self.requests.append((request.method, host, request.url.path))
            return self._storage(request)
        if host == MCP_HOST and request.url.path == "/mcp":
            self.requests.append((request.method, host, request.url.path))
            return self._rpc(request)
        return await super()._route(request)

    def _bearer_ok(self, request: httpx.Request) -> bool:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return False
        token = auth.removeprefix("Bearer ")
        return any(token in g.access for g in self.live_grants())

    def _rpc(self, request: httpx.Request) -> httpx.Response:
        if not self._bearer_ok(request):
            return super()._mcp(request, "/mcp")
        if self.http_status is not None:
            return httpx.Response(self.http_status)
        if request.method == "DELETE":
            self.sessions.discard(request.headers.get("mcp-session-id", ""))
            return httpx.Response(200)
        if request.method == "GET":
            return httpx.Response(405)
        msg = json.loads(request.content)
        method = msg.get("method")
        if method == "initialize":
            sid = secrets.token_hex(8)
            self.sessions.add(sid)
            return self._result(
                msg,
                {
                    "protocolVersion": msg["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake-recorder", "version": "1"},
                },
                headers={"mcp-session-id": sid},
            )
        if request.headers.get("mcp-session-id") not in self.sessions:
            return httpx.Response(404)
        if "id" not in msg:  # a notification
            return httpx.Response(202)
        if method == "tools/list":
            names = LEGACY_TOOLS if self.tool_set == "legacy" else CURRENT_TOOLS
            return self._result(msg, {"tools": [self._tool(n) for n in names]})
        if method == "tools/call":
            name = msg["params"]["name"]
            args = msg["params"].get("arguments") or {}
            self.tool_calls.append((name, args))
            if name in self.fail_tools:
                return self._tool_result(msg, "Internal error while reading the file", error=True)
            if name == "list_files":
                return self._tool_result(msg, json.dumps(self._list_files(args)))
            if name == "get_file":
                body = self._get_file(args.get("file_id", ""))
                if body is None:
                    return self._tool_result(msg, "file not found", error=True)
                return self._tool_result(msg, json.dumps(body))
            return self._tool_result(msg, "unknown tool", error=True)
        return self._result(msg, {})

    @staticmethod
    def _tool(name: str) -> dict[str, Any]:
        props: dict[str, Any] = {}
        if name == "list_files":
            props = {
                "date_from": {"type": "string"},
                "date_to": {"type": "string"},
                "page": {"type": "integer"},
            }
        elif name in ("get_file", "get_note", "get_transcript"):
            props = {"file_id": {"type": "string"}}
        return {"name": name, "inputSchema": {"type": "object", "properties": props}}

    @staticmethod
    def _result(
        msg: dict[str, Any], result: Any, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode(),
            headers={"content-type": "application/json", **(headers or {})},
        )

    def _tool_result(
        self, msg: dict[str, Any], text: str, *, error: bool = False
    ) -> httpx.Response:
        return self._result(msg, {"content": [{"type": "text", "text": text}], "isError": error})

    # --- the recorder's data ---------------------------------------------------

    def _list_files(self, args: dict[str, Any]) -> dict[str, Any]:
        lo = datetime.date.fromisoformat(args["date_from"]) if args.get("date_from") else None
        hi = datetime.date.fromisoformat(args["date_to"]) if args.get("date_to") else None
        rows = [
            r
            for r in self.recordings.values()
            if (lo is None or r.start.date() >= lo) and (hi is None or r.start.date() <= hi)
        ]
        rows.sort(key=lambda r: r.start, reverse=True)
        page = int(args.get("page") or 1)
        chunk = rows[(page - 1) * self.page_size : page * self.page_size]
        return {
            "type": "list",
            "data": [
                {
                    "id": r.id,
                    "name": r.name,
                    "created_at": r.start.isoformat().replace("+00:00", "Z"),
                    "start_at": r.start.isoformat().replace("+00:00", "Z"),
                    "duration": r.duration_ms,
                }
                for r in chunk
            ],
            "page": page,
            "page_size": self.page_size,
        }

    def _presign(self, host: str, path: str, content: bytes) -> str:
        key = f"{path}?X-Amz-Signature={secrets.token_hex(8)}"
        self.blobs[key] = (content, time.monotonic() + self.link_ttl)
        return f"https://{host}{key}"

    def _block(
        self, rec: FakeRecording, kind: str, payload: Any, *, gz: bool, state: str = "completed"
    ) -> dict[str, Any]:
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        content = gzip.compress(raw.encode()) if gz else raw.encode()
        ext = ".json.gz" if gz else (".md" if kind == "auto_sum_note" else ".json")
        return {
            "data_type": kind,
            "data_content": raw if rec.inline else "",
            "data_link": rec.data_link
            or self._presign(rec.link_host, f"/{rec.id}/{kind}{ext}", content),
            "availability": "available",
            "processing_state": state,
        }

    def _get_file(self, file_id: str) -> dict[str, Any] | None:
        rec = self.recordings.get(file_id)
        if rec is None:
            return None
        sources: list[dict[str, Any]] = []
        if rec.transcript is not None:
            segs = [
                {
                    "start_time": start,
                    "end_time": start + 1000,
                    "content": text,
                    "speaker": speaker,
                    "original_speaker": speaker,
                }
                for speaker, start, text in rec.transcript
            ]
            sources.append(self._block(rec, "transaction", segs, gz=True))
            if rec.outline:
                sources.append(
                    self._block(
                        rec,
                        "outline",
                        [{"start_time": s, "end_time": s + 1, "topic": t} for s, t in rec.outline],
                        gz=False,
                    )
                )
        else:
            sources.append(
                {
                    "data_type": "transaction",
                    "data_content": "",
                    "data_link": "",
                    "availability": "unavailable",
                    "processing_state": "not_started",
                }
            )
        if rec.marks:
            sources.append(
                self._block(
                    rec,
                    "mark_memo",
                    [{"timestamp": m, "mark_type": 0, "picture_link": ""} for m in rec.marks],
                    gz=False,
                    state="unknown",
                )
            )
        notes = (
            [{**self._block(rec, "auto_sum_note", rec.summary, gz=False), "data_title": "Summary"}]
            if rec.summary is not None
            else []
        )
        body: dict[str, Any] = {
            "id": rec.id,
            "name": rec.name,
            "created_at": rec.start.isoformat().replace("+00:00", "Z"),
            "start_at": rec.start.isoformat().replace("+00:00", "Z"),
            "duration": rec.duration_ms,
            "source_list": sources,
            "note_list": notes,
        }
        if rec.audio is not None:
            body["presigned_url"] = rec.audio_link or self._presign(
                S3_HOST, f"/{rec.id}/audio.ogg", rec.audio
            )
        return body

    def _storage(self, request: httpx.Request) -> httpx.Response:
        if "authorization" in request.headers:
            # A presigned URL carries its own credential: another one is a
            # leak of the server's bearer, and S3 refuses two auth mechanisms.
            return httpx.Response(400, content=b"InvalidArgument: two auth mechanisms")
        key = request.url.raw_path.decode()
        self.downloads.append(urlsplit(key).path)
        found = self.blobs.get(key)
        if found is None:
            return httpx.Response(404)
        content, expires = found
        if time.monotonic() > expires or not parse_qs(urlsplit(key).query):
            return httpx.Response(403, content=b"<Error><Code>AccessDenied</Code></Error>")
        return httpx.Response(200, content=content)
