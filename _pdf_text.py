"""The text a ReportLab PDF prints, read with the standard library alone.

A test that asserts only the ``%PDF`` magic bytes stays green while a wording
is missing, doubled or stripped of its markup, so the invoice tests read the
page. Neither ``pdftotext`` nor a PDF package is installed in the pipeline, and
a test that skips where the tool is absent guards nothing there.

Scope, on purpose: content streams filtered by ASCII85 and Flate, text shown
with ``Tj`` in a font with a single-byte Latin encoding, which is what
ReportLab writes for its built-in fonts. It is not a PDF reader: a glyph
ReportLab takes from its Symbol or ZapfDingbats fallback comes back as the byte
of that font, not as the character. Repo-root module so core/tests and
api/tests can both import it (the root conftest puts this dir on sys.path).
"""

from __future__ import annotations

import base64
import re
import zlib

#: One object that is a stream: its dictionary never runs into the next object.
_STREAM = re.compile(
    rb"\bobj\s*<<(?P<dict>(?:(?!endobj).)*?)>>\s*stream\r?\n(?P<body>.*?)endstream", re.DOTALL
)
#: A literal string operand of ``Tj``: escapes are consumed in pairs, so an
#: escaped parenthesis never ends it.
_SHOWN = re.compile(rb"\((?P<text>(?:\\.|[^\\()])*)\)\s*Tj", re.DOTALL)
#: The operators that move to another line or place. Between two strings with
#: none of them only the font or the colour changed, and the text runs on.
_MOVED = re.compile(rb"T\*|\b(?:Td|TD|Tm|BT|ET)\b")
_ESCAPE = re.compile(rb"\\([0-7]{1,3}|.)", re.DOTALL)
_CONTROLS = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}


def _unescape(match: re.Match[bytes]) -> bytes:
    code = match.group(1)
    if code.isdigit():
        return bytes([int(code, 8)])
    return _CONTROLS.get(code, code)


def _content(stream_dict: bytes, body: bytes) -> bytes:
    if b"/ASCII85Decode" in stream_dict:
        body = base64.a85decode(body.strip().removesuffix(b"~>"))
    if b"/FlateDecode" in stream_dict:
        body = zlib.decompress(body)
    return body


def _shown(content: bytes) -> str:
    out: list[str] = []
    end = 0
    for operand in _SHOWN.finditer(content):
        if _MOVED.search(content, end, operand.start()):
            out.append(" ")
        out.append(_ESCAPE.sub(_unescape, operand["text"]).decode("cp1252"))
        end = operand.end()
    return "".join(out)


def pdf_text(pdf: bytes) -> str:
    """Every string the PDF shows, in drawing order, whitespace folded.

    A paragraph is wrapped into one string per line, so a space where the line
    changes gives the wording back as it was written. Raises when nothing was
    read: an empty answer would satisfy any ``not in``."""
    pages = (
        _shown(_content(stream["dict"], stream["body"]))
        for stream in _STREAM.finditer(pdf)
        if not re.search(rb"/Subtype\s*/Image", stream["dict"])
    )
    text = " ".join(" ".join(pages).split())
    if not text:
        raise AssertionError("no text was read from the PDF")
    return text
