"""Markdown-aware anchor resolution for inline suggestions.

A suggestion's anchor (``original_text`` + W3C ``prefix``/``suffix``) is
captured by the SPA from the editor's *rendered* text
(``doc.textBetween(from, to, ' ')``): markdown syntax stripped, links
reduced to their text, images/math contributing nothing, block
boundaries joined by a single space. The document body, however, is
stored as *markdown source*. Splicing the rendered quote into the source
directly (the old ``str.find``) fails the moment they differ — inline
formatting (``**bold**``), links, math, or a selection spanning blocks.

This module resolves the anchor in the SAME rendered domain the editor
captured it in, then maps the located span back to *source* offsets via a
per-character source map, and validates the splice by re-rendering: the
candidate body must render to exactly ``head + render(proposed) + tail``.
That equality makes corruption structurally impossible — either a
faithful splice or a decline (STALE). One authoritative path, shared by
the web, CLI and MCP accept flows, with no persisted character offsets
(the map is recomputed from the live body every time, so the anchor
survives prior edits and only goes stale when the rendered quote is no
longer uniquely locatable).

The renderer mirrors the editor's markdown-it configuration (CommonMark +
GFM strikethrough/table + the project's ``$...$`` / ``$$...$$`` math
rules, linkify/typographer OFF). Constructs this module does not model
exactly degrade to STALE (a safe no-op), never to a corrupting splice.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token


# --------------------------------------------------------------------------
# markdown-it instance mirroring the editor (web/src/components/RichEditor.tsx
# + MarkdownMath.ts): CommonMark + strikethrough + table + inline/block math,
# linkify + typographer OFF (they would substitute characters and break the
# verbatim source mapping).
# --------------------------------------------------------------------------
def _math_inline(state: StateInline, silent: bool) -> bool:
    """Port of MarkdownMath.ts inlineMathRule: ``$...$`` on one line, with
    the currency heuristics (no whitespace adjacency, no digit right after
    the closing ``$``)."""
    src = state.src
    start = state.pos
    maximum = state.posMax
    if start >= maximum or src[start] != "$":
        return False
    nxt = src[start + 1] if start + 1 < maximum else ""
    if nxt in ("$", " ", "\t", "\n", ""):
        return False
    pos = start + 1
    found = -1
    while pos < maximum:
        c = src[pos]
        if c == "\\":
            pos += 2
            continue
        if c == "\n":
            return False
        if c == "$":
            found = pos
            break
        pos += 1
    if found < 0:
        return False
    prev = src[found - 1]
    if prev in (" ", "\t"):
        return False
    after = src[found + 1] if found + 1 < maximum else ""
    if after and after.isdigit():
        return False
    if not silent:
        token = state.push("math_inline", "span", 0)
        token.markup = "$"
        token.content = src[start + 1 : found]
    state.pos = found + 1
    return True


def _math_block(state: StateBlock, start_line: int, end_line: int, silent: bool) -> bool:
    """Port of MarkdownMath.ts blockMathRule: ``$$...$$`` (single or
    multi-line)."""
    pos = state.bMarks[start_line] + state.tShift[start_line]
    maximum = state.eMarks[start_line]
    if pos + 2 > maximum:
        return False
    if state.src[pos : pos + 2] != "$$":
        return False
    first_line = state.src[pos + 2 : maximum]
    last_line = start_line
    content = ""
    if first_line.rstrip().endswith("$$"):
        content = first_line.rstrip()[:-2].strip()
    else:
        found = False
        line = start_line + 1
        while line < end_line:
            pos = state.bMarks[line] + state.tShift[line]
            maximum = state.eMarks[line]
            text = state.src[pos:maximum].rstrip()
            if text.endswith("$$"):
                last_line = line
                head = first_line.strip()
                tail = text[:-2].rstrip()
                middle = [
                    state.src[state.bMarks[m] + state.tShift[m] : state.eMarks[m]]
                    for m in range(start_line + 1, line)
                ]
                parts = [p for p in (head, "\n".join(middle) if middle else "", tail) if p]
                content = "\n".join(parts)
                found = True
                break
            line += 1
        if not found:
            return False
    if silent:
        return True
    token = state.push("math_block", "div", 0)
    token.block = True
    token.markup = "$$"
    token.content = content
    token.map = [start_line, last_line + 1]
    state.line = last_line + 1
    return True


def _build_md() -> MarkdownIt:
    md = MarkdownIt("commonmark").enable("strikethrough").enable("table")
    md.inline.ruler.after("escape", "math_inline", _math_inline)
    md.block.ruler.before(
        "fence",
        "math_block",
        _math_block,
        {"alt": ["paragraph", "reference", "blockquote", "list"]},
    )
    return md


_MD = _build_md()


# --------------------------------------------------------------------------
# line-ending normalisation (CRLF/CR -> LF) with a map back to the original
# offsets, so the splice preserves the document's untouched line endings.
# --------------------------------------------------------------------------
def _normalize(body: str) -> tuple[str, list[int]]:
    norm: list[str] = []
    omap: list[int] = []  # omap[i] = original offset of norm[i]
    i = 0
    n = len(body)
    while i < n:
        c = body[i]
        if c == "\r":
            norm.append("\n")
            omap.append(i)
            i += 2 if i + 1 < n and body[i + 1] == "\n" else 1
        else:
            norm.append(c)
            omap.append(i)
            i += 1
    omap.append(n)  # sentinel: a span end at len(norm) maps to len(body)
    return "".join(norm), omap


def _line_offsets(body: str) -> list[int]:
    offs = [0]
    for i, ch in enumerate(body):
        if ch == "\n":
            offs.append(i + 1)
    return offs


# Per-character source map entry: the rendered char and the [start, end)
# source span of its OWN bytes (the "inner edge": end is just past the
# char's last source byte, never past a following delimiter).
@dataclass(frozen=True)
class _Char:
    ch: str
    src_start: int
    src_end: int


# Source spans of an inline run's paired delimiters: the opening
# (``open_start``..``open_end``, e.g. ``**`` or ``[``) and the closing
# (``close_start``..``close_end``, e.g. ``**`` or ``](url)``). Used to detect
# and repair a splice span that straddles a run edge.
@dataclass(frozen=True)
class _Region:
    open_start: int
    open_end: int
    close_start: int
    close_end: int


# Mark/atom token types and how much source they consume; handled in
# _render_inline below.
_MARK_OPEN_CLOSE = {
    "strong_open",
    "strong_close",
    "em_open",
    "em_close",
    "s_open",
    "s_close",
}


def _render_inline(
    content: str, children: list[Token], src: SourceMap
) -> tuple[list[_Char], list[_Region]]:
    """Render one block's inline ``content`` to ``_Char`` cells, mirroring
    ProseMirror textBetween: marks contribute only their text, links only
    their link-text, images/math nothing, softbreak a single space,
    hardbreak nothing. ``src`` maps ``content`` to the body. A cursor walks
    ``content`` alongside the tokens; where it cannot be tracked exactly the
    cells drift, and the re-render gate in resolve_anchor turns any drift
    into a safe STALE, never a corrupting splice.

    Also returns the source spans of each inline RUN's paired delimiters
    (``**``/``*``/``~~`` for marks, ``[`` + ``](url)`` for links, the fence
    backticks for inline code), so resolve_anchor can detect a selection that
    straddles a run edge (one delimiter inside the splice span, its partner
    outside) and extend the span to swallow the whole run rather than leave
    an orphaned delimiter that would corrupt the body."""
    out: list[_Char] = []
    regions: list[_Region] = []
    stack: list[tuple[int, int]] = []  # open (src_start, src_end) for marks/links
    c = 0  # cursor into content
    n = len(content)

    def skip(run: str) -> None:
        nonlocal c
        if content[c : c + len(run)] == run:
            c += len(run)
        else:
            idx = content.find(run, c)
            if idx >= 0:
                c = idx + len(run)

    for child in children:
        t = child.type
        if t == "text":
            for char in child.content:
                s0, c = text_char_source(content, c, char)
                out.append(_Char(char, src.at(s0), src.end(c)))
        elif t in _MARK_OPEN_CLOSE:
            mk = child.markup or ""
            if t.endswith("_open"):
                o_start = src.at(c)
                skip(mk)
                stack.append((o_start, src.end(c)))
            else:
                cl_start = src.at(c)
                skip(mk)
                if stack:
                    o0, o1 = stack.pop()
                    regions.append(_Region(o0, o1, cl_start, src.end(c)))
        elif t == "code_inline":
            mk = child.markup or "`"
            o_start = src.at(c)
            skip(mk)
            o_end = src.end(c)
            close = content.find(mk, c)
            region_end = close if close >= 0 else n
            span = max(1, region_end - c)
            for k, char in enumerate(child.content):
                off = src.at(c + min(k, span - 1))
                out.append(_Char(char, off, off + 1))
            if close >= 0:
                regions.append(_Region(o_start, o_end, src.at(close), src.end(close + len(mk))))
            c = (close + len(mk)) if close >= 0 else n
        elif t == "softbreak":
            nl = content.find("\n", c)
            pos = nl if nl >= 0 else c
            out.append(_Char(" ", src.at(pos), src.at(pos) + 1))
            c = skip_line_indent(content, pos + 1)
        elif t == "hardbreak":
            nl = content.find("\n", c)
            c = skip_line_indent(content, nl + 1) if nl >= 0 else n
        elif t == "link_open":
            idx = content.find("[", c)
            if idx >= 0:
                stack.append((src.at(idx), src.at(idx) + 1))
                c = idx + 1
        elif t == "link_close":
            br = content.find("]", c)
            par = content.find(")", br if br >= 0 else c)
            cl_start = src.at(br if br >= 0 else c)
            if par >= 0:
                c = par + 1
                cl_end = src.end(c)
            elif br >= 0:
                c = br + 1
                cl_end = src.end(c)
            else:
                cl_end = src.at(c)
            if stack:
                o0, o1 = stack.pop()
                regions.append(_Region(o0, o1, cl_start, cl_end))
        elif t == "image":
            par = content.find(")", c)
            c = (par + 1) if par >= 0 else n
        elif t == "math_inline":
            d1 = content.find("$", c)
            d2 = content.find("$", d1 + 1) if d1 >= 0 else -1
            c = (d2 + 1) if d2 >= 0 else n
        # html_inline / unknown: emit nothing, leave cursor (html:false in
        # the editor means raw HTML arrives as text tokens, handled above).
    return out, regions


_ENTITY_RE = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")


def text_char_source(content: str, c: int, char: str) -> tuple[int, int]:
    """Where in ``content`` one character of a text token comes from, read
    at cursor ``c``: the end of its source (the next cursor). A backslash
    escape and a character reference (``&amp;``, ``&#35;``) are the source of
    the one character they produce; anything else that does not match is a
    drift of one character, which no construct of this configuration makes
    (typographer and linkify are off)."""
    n = len(content)
    if c < n and content[c] == "\\" and c + 1 < n and content[c + 1] == char:
        return c, c + 2
    if c < n and content[c] == "&":
        # Before the plain match: ``&amp;`` is one ``&``, not the first of
        # five characters.
        m = _ENTITY_RE.match(content, c)
        if m is not None and html.unescape(m.group(0)) == char:
            return c, m.end()
    if c < n and content[c] == char:
        return c, c + 1
    return min(c, n), min(c + 1, n)


def skip_line_indent(content: str, c: int) -> int:
    """The cursor past the spaces and tabs that open a continuation line:
    markdown-it's newline rule drops them, so no token carries them."""
    n = len(content)
    while c < n and content[c] in " \t":
        c += 1
    return c


@dataclass(frozen=True)
class SourceMap:
    """Source offset of every character of a token's ``content``.

    markdown-it builds the content of a block from its source lines with
    the block's markers taken off each of them: the ``> `` of a quote, the
    indentation of a list item's continuation lines or of an indented code
    block, the whitespace trimmed at the two ends of a paragraph or a table
    cell. Content and source therefore agree line by line and differ only
    in where each line starts, so the map is built line by line, and it is
    exact wherever the content line is a verbatim piece of its source line.
    ``offsets`` has one entry per content character plus one for the end."""

    offsets: list[int]

    def at(self, i: int) -> int:
        """Source offset of content position ``i``."""
        return self.offsets[min(max(i, 0), len(self.offsets) - 1)]

    def end(self, i: int) -> int:
        """Source offset just past content position ``i - 1``: the exclusive
        end of a span of content that ends at ``i``."""
        return self.at(i - 1) + 1 if i > 0 else self.at(0)


def source_map(
    body: str, line_off: list[int], content: str, first_line: int, floor: int, *, cell: bool
) -> SourceMap:
    """The :class:`SourceMap` of ``content``, whose first line is source line
    ``first_line`` of ``body`` (LF-normalised).

    A content line is a suffix of its source line (the markers are a
    prefix), up to whitespace trimmed at its end; a table cell is a piece of
    its row, found from ``floor``, the end of what the previous token took,
    so two cells with the same text map to their own places. A line that is
    not found verbatim (a tab that markdown-it expanded into spaces) maps
    from where it would start, which is the drift the callers' checks are
    there for."""
    offsets: list[int] = []
    lines = content.split("\n")
    last = len(line_off) - 1
    for j, cl in enumerate(lines):
        li = min(first_line + j, last)
        ls = line_off[li]
        le = line_off[li + 1] - 1 if li + 1 < len(line_off) else len(body)
        lo = max(ls, floor) if j == 0 else ls
        seg = body[ls:le]
        idx = -1
        if not cell:
            for tail in (seg, seg.rstrip(" \t")):
                if tail.endswith(cl) and ls + len(tail) - len(cl) >= lo:
                    idx = ls + len(tail) - len(cl)
                    break
        if idx < 0:
            idx = body.find(cl, lo, le)
        if idx < 0:
            idx = lo
        offsets.extend(idx + k for k in range(len(cl)))
        if j < len(lines) - 1:
            offsets.append(max(idx + len(cl), min(le, len(body))))
        else:
            offsets.append(idx + len(cl))
    return SourceMap(offsets)


def inline_source_maps(body: str, tokens: list[Token]) -> dict[int, SourceMap]:
    """The :class:`SourceMap` of every inline token, keyed by its index in
    ``tokens``. Tokens come in source order, so each search starts where
    the previous token ended."""
    line_off = _line_offsets(body)
    out: dict[int, SourceMap] = {}
    floor = 0
    prev = ""
    for i, tok in enumerate(tokens):
        if tok.type == "inline" and tok.map:
            sm = source_map(
                body, line_off, tok.content, tok.map[0], floor, cell=prev in ("th_open", "td_open")
            )
            out[i] = sm
            floor = sm.offsets[-1]
        elif tok.type == "inline":
            idx = body.find(tok.content, floor)
            base = idx if idx >= 0 else floor
            out[i] = SourceMap([base + k for k in range(len(tok.content) + 1)])
        prev = tok.type
    return out


def _render_with_map(body: str) -> tuple[str, list[_Char], list[_Region]]:
    """Render ``body`` (assumed LF-normalised) to the flat text domain that
    equals ``textBetween(0, end, ' ')`` over the editor's ProseMirror doc,
    with a per-character source map and the inline-run delimiter spans."""
    tokens = _MD.parse(body)
    line_off = _line_offsets(body)
    maps = inline_source_maps(body, tokens)
    chars: list[_Char] = []
    regions: list[_Region] = []
    # A block separator is owed only AFTER a block that actually produced
    # rendered text — mirroring prosemirror ``Fragment.textBetween``, whose
    # ``separated`` flag is reset by real text/leaf output, never latched on
    # by an empty block. A paragraph that renders to zero chars (image-only
    # ``![](x)`` or inline-math-only ``$x$``) must NOT make ``emitted`` true,
    # or the next block emits a SECOND space where the editor's capture put
    # one, and every cross-figure suggestion then STALEs on accept.
    emitted = False
    floor = 0
    for i, tok in enumerate(tokens):
        if tok.type == "inline":
            src = maps[i]
            floor = src.offsets[-1]
            if emitted:
                chars.append(_Char(" ", src.at(0), src.at(0)))
            before = len(chars)
            cells, regs = _render_inline(tok.content, tok.children or [], src)
            chars.extend(cells)
            regions.extend(regs)
            emitted = len(chars) > before
        elif tok.type in ("fence", "code_block"):
            # textBetween emits a code block's literal text (interior
            # newlines kept, trailing newline dropped) as one textblock.
            # Its lines are its source lines less the block's indentation
            # (and, for a fence, less the opening and closing fence lines).
            text = tok.content[:-1] if tok.content.endswith("\n") else tok.content
            first = (tok.map[0] + (1 if tok.type == "fence" else 0)) if tok.map else 0
            src = source_map(body, line_off, text, first, floor, cell=False)
            floor = src.offsets[-1]
            if emitted:
                chars.append(_Char(" ", src.at(0), src.at(0)))
            before = len(chars)
            for k, ch in enumerate(text):
                chars.append(_Char(ch, src.at(k), src.at(k) + 1))
            emitted = len(chars) > before
        # horizontal_rule / math_block and other non-text blocks: emit
        # nothing and NO separator (matches textBetween).
    return "".join(c.ch for c in chars), chars, regions


def render_text(body: str) -> str:
    """The rendered-text projection of a markdown body, equal to the
    editor's ``doc.textBetween(0, end, ' ')``. Exposed for tests and for
    rendering the proposed replacement standalone."""
    norm, _ = _normalize(body)
    return _render_with_map(norm)[0]


def parse(norm_body: str) -> list[Token]:
    """The token stream of an LF-normalised body under the editor's
    markdown configuration: what a fence, inline code or a link IS, for any
    reader that has to agree with the editor about it."""
    return _MD.parse(norm_body)


def _build_rendered_md() -> MarkdownIt:
    from mdit_py_plugins.footnote import footnote_plugin

    return _build_md().use(footnote_plugin)


_MD_RENDERED = _build_rendered_md()


def parse_rendered(norm_body: str) -> list[Token]:
    """The token stream of an LF-normalised body as the web renders it for a
    reader (remark-gfm): the editor's configuration with GFM footnotes,
    whose body is block content. For a reader that has to agree with what a
    person saw, not with the editor's source offsets: a quote inside a
    footnote is a quote (sixth verification of task b871a510). Kept apart
    from :func:`parse`, whose token stream the anchors of suggestions are
    resolved against."""
    return _MD_RENDERED.parse(norm_body)


# The opening line of a footnote definition, ``[^label]:``, at the start of
# a line or after the markers of the containers it may sit in (a quote, a
# list item), whatever the label: GFM compares labels without regard to
# case, so a definition the server's parser drops as unreferenced is one
# the web may render.
_FOOTNOTE_DEFINITION = re.compile(
    r"^(?:[ \t]*(?:>|[-+*]|\d{1,9}[.)])[ \t]*)*[ \t]{0,3}\[\^[^\]\n]+\]:"
)


def footnote_definition_lines(norm_body: str) -> set[int]:
    """The lines of an LF-normalised body that any footnote definition may
    span, referenced or not: its opening line, every line up to the next
    blank one (a paragraph continues lazily), and after a blank line the
    lines indented as its continuation. Wider than any renderer's reading,
    never narrower, for a reader that must not take a footnote's text for
    the body's (seventh verification of task b871a510: the web pairs
    ``[^A]`` with ``[^a]``, the server's parser does not)."""
    spans: set[int] = set()
    inside = after_blank = False
    for n, line in enumerate(norm_body.split("\n")):
        blank = not line.strip()
        if _FOOTNOTE_DEFINITION.match(line):
            inside = True
        elif inside and after_blank and not blank and not line.startswith(("    ", "\t")):
            inside = False
        if inside:
            spans.add(n)
        after_blank = blank
    return spans


def normalise_line_endings(body: str) -> str:
    """``body`` with CRLF and CR turned into LF: the coordinate system every
    source offset in this module is expressed in."""
    return _normalize(body)[0]


def rendered_source_spans(norm_body: str) -> tuple[str, list[tuple[int, int]]]:
    """The rendered text of an LF-normalised body and, for each rendered
    character, the ``[start, end)`` span of ``norm_body`` it comes from.

    This is what lets a caller that found something in the SOURCE (a
    reference token, say) quote it in the RENDERED domain a reader sees: the
    rendered characters of a source span ``[s, e)`` are those whose own span
    lies inside it. A block separator has an empty span (``start == end``,
    at the block it precedes), so a caller selecting non-empty spans never
    picks one up at the edge of a reference that opens a block."""
    rendered, chars, _ = _render_with_map(norm_body)
    return rendered, [(c.src_start, c.src_end) for c in chars]


@dataclass(frozen=True)
class Located:
    """Source span ``[src_start, src_end)`` of the ORIGINAL body to replace."""

    src_start: int
    src_end: int


def _locate(
    full: str, original: str, prefix: str | None, suffix: str | None
) -> tuple[int, int] | None:
    """Rendered-domain locate, mirroring the editor decoration and the old
    splice: an anchored (prefix+original+suffix) needle that occurs exactly
    once wins; else a unique bare ``original``; else None (ambiguous/gone)."""
    pfx = prefix or ""
    sfx = suffix or ""
    needle = pfx + original + sfx
    if needle != original and full.count(needle) == 1:
        i = full.find(needle) + len(pfx)
        return i, i + len(original)
    if full.count(original) == 1:
        i = full.find(original)
        return i, i + len(original)
    return None


def resolve_anchor(
    body: str,
    *,
    original: str,
    prefix: str | None,
    suffix: str | None,
    proposed: str,
) -> Located | None:
    """Resolve a suggestion anchor to a faithful source span, or None when
    it cannot be applied without ambiguity or corruption.

    Faithfulness is proven, not assumed: the candidate body must render to
    exactly ``head + render(proposed) + tail`` (the rendered text outside
    the span is byte-identical and the span became the proposed content).
    Any drift in the source map, a cross-mark/partial-link straddle, or a
    block-structure collapse fails this equality and yields None -> STALE.
    """
    if not original:
        return None
    norm, omap = _normalize(body)
    full, chars, regions = _render_with_map(norm)
    if len(chars) != len(full):  # invariant; defensive
        return None
    loc = _locate(full, original, prefix, suffix)
    if loc is None:
        return None
    s, e = loc
    if not (0 <= s < e <= len(chars)):
        return None
    src_start = chars[s].src_start
    src_end = chars[e - 1].src_end
    if not (0 <= src_start <= src_end <= len(norm)):
        return None
    # Edge-of-mark straddle repair: when the located source span covers exactly
    # one delimiter of an inline run (e.g. the opening ``**`` of a bold whose
    # content ends the selection, or the ``[`` of a link whose text starts it)
    # a naive contiguous splice leaves the partner delimiter orphaned, and the
    # re-render gate below would reject the (otherwise valid) edit. Grow the
    # span to swallow the whole run, dropping the now-meaningless formatting
    # (faithful in the rendered domain), until no run is half-covered. The gate
    # remains the arbiter, so an over-reach can only decline (STALE), never
    # corrupt.
    changed = True
    while changed:
        changed = False
        for reg in regions:
            open_in = src_start <= reg.open_start and reg.open_end <= src_end
            close_in = src_start <= reg.close_start and reg.close_end <= src_end
            if open_in != close_in:
                ns = min(src_start, reg.open_start)
                ne = max(src_end, reg.close_end)
                if ns != src_start or ne != src_end:
                    src_start, src_end = ns, ne
                    changed = True
    if not (0 <= src_start <= src_end <= len(norm)):
        return None
    prop_norm, _ = _normalize(proposed)
    candidate = norm[:src_start] + prop_norm + norm[src_end:]
    expected = full[:s] + render_text(proposed) + full[e:]
    if _render_with_map(candidate)[0] != expected:
        return None
    return Located(omap[src_start], omap[src_end])


def splice(
    body: str,
    *,
    original: str,
    proposed: str,
    prefix: str | None,
    suffix: str | None,
) -> str | None:
    """Apply ``original -> proposed`` to the markdown ``body`` at the
    resolved anchor. Returns the new body, or None when the anchor is no
    longer faithfully locatable (the caller raises SUGGESTION_STALE)."""
    loc = resolve_anchor(body, original=original, prefix=prefix, suffix=suffix, proposed=proposed)
    if loc is None:
        return None
    return body[: loc.src_start] + proposed + body[loc.src_end :]


# --------------------------------------------------------------------------
# SOURCE-domain anchoring (the current one).
#
# Everything above resolves an anchor captured from the editor's RENDERED
# text and maps it back to source offsets. That machinery exists because the
# editor's domain and the storage domain differed: the SPA captured
# ``doc.textBetween(...)`` off a ProseMirror tree while the body was markdown.
#
# The markdown editor's document IS the markdown now, so a selection is a
# source span and the two domains have collapsed into one. Locating is
# ``str.find`` on the body, and the rendered projection is not needed at all.
#
# What still has to be defended is the SPLICE. An agent can propose any
# string through MCP, and a replacement that changes the BLOCK STRUCTURE
# corrupts the document even though it applies cleanly: `foo | bar` inside a
# two-column table row makes a three-cell row and GFM drops the extra cell;
# `\n\n` inside a list item splits the list; a ``` run inside a fence
# truncates it; a leading `#` promotes a paragraph to a heading. The
# re-render equality gate used to catch all of those as a side effect. Its
# replacement is a cheap, explainable structural check.
# --------------------------------------------------------------------------


# Characters of context on each side of a quote. Matches what the SPA
# captures, so a migrated anchor and a freshly captured one are the same
# shape and the locator treats them identically.
_CONTEXT = 24


def locate_source_span(
    body: str, *, original: str, prefix: str | None, suffix: str | None
) -> tuple[int, int] | None:
    """Locate a SOURCE-domain anchor in ``body``: ``[start, end)`` or None.

    Same uniqueness rule as the rendered locator, which is the rule the
    editor's own painting uses: an anchored ``prefix + original + suffix``
    that occurs exactly once wins; failing that, a bare ``original`` that
    occurs exactly once; otherwise None (gone, or ambiguous). Ambiguity
    declines rather than guessing, because guessing here edits the wrong
    passage of somebody's document.
    """
    if not original:
        return None
    return _locate(body, original, prefix, suffix)


def source_quote_for(
    body: str, *, original: str, prefix: str | None, suffix: str | None
) -> tuple[str, str, str] | None:
    """The SOURCE-domain (quote, prefix, suffix) for an anchor captured in
    the RENDERED domain, or None when the rendered anchor no longer resolves.

    This is the migration's whole job, and it is deterministic rather than a
    guess: ``resolve_anchor`` already returns source offsets, so
    ``body[src_start:src_end]`` IS the source text the rendered quote covers.
    The surrounding context is taken from the same body, in the same window
    the SPA uses when it captures one.
    """
    loc = resolve_anchor(body, original=original, prefix=prefix, suffix=suffix, proposed=original)
    if loc is None:
        return None
    s, e = loc.src_start, loc.src_end
    if not (0 <= s < e <= len(body)):
        return None
    return body[s:e], body[max(0, s - _CONTEXT) : s], body[e : e + _CONTEXT]


def _unescaped_pipes(line: str) -> int:
    r"""Cell separators in a table row: ``|`` characters not backslash-escaped.
    ``\|`` is a literal pipe INSIDE a cell, not a separator."""
    count = 0
    i = 0
    while i < len(line):
        if line[i] == "\\":
            i += 2
            continue
        if line[i] == "|":
            count += 1
        i += 1
    return count


def block_shape(body: str) -> tuple[tuple[object, ...], ...]:
    """The block structure of ``body``, as a comparable value.

    Block tokens only: the inline content is what a suggestion is allowed to
    change, and the structure around it is what it must not.

    Two things beyond the obvious token stream, both found by tests rather
    than by reasoning, and both cases where a CORRUPTING change leaves the
    token sequence untouched:

    ``hidden`` is in the tuple because a TIGHT list and a LOOSE one emit the
    same tokens -- markdown-it marks a tight item's paragraph hidden rather
    than omitting it. Without it, inserting a blank line into a list passed
    the gate while visibly restructuring the list.

    Table rows are compared by their SOURCE cell count, because markdown-it
    emits one ``td`` per HEADER column and silently drops the rest: a row that
    gained a cell has a byte-identical token stream, and the author's last
    cell has simply become invisible. That is precisely the splice an agent
    produces by proposing ``foo | bar`` for ``foo`` inside a table, which is
    the case this gate exists for.
    """
    md = _build_md()
    tokens = md.parse(body, {})
    shape: list[tuple[object, ...]] = [
        (t.type, t.tag, t.level, t.hidden) for t in tokens if t.type != "inline"
    ]
    lines = body.split("\n")
    for tok in tokens:
        if tok.type != "table_open" or not tok.map:
            continue
        start, end = tok.map
        for n in range(start, min(end, len(lines))):
            # Keyed by the row's position WITHIN the table, so an edit
            # elsewhere that shifts line numbers does not read as a change.
            shape.append(("table_row", n - start, _unescaped_pipes(lines[n])))
    return tuple(shape)


# A quote containing a blank line spans blocks: its author is editing
# across a boundary deliberately.
_MULTI_BLOCK = re.compile(r"\n[ \t]*\n")


def splice_source(
    body: str, *, original: str, proposed: str, prefix: str | None, suffix: str | None
) -> str | None:
    """Apply a SOURCE-domain ``original -> proposed`` to ``body``.

    Returns the new body, or None when the anchor cannot be located or the
    replacement would change the document's block structure. The structural
    gate is what stands in for the rendered path's re-render equality: it
    catches a table row gaining a cell, a list item splitting in two, a fence
    being truncated and a paragraph being promoted to a heading, which are
    the ways a cleanly-applied splice still corrupts a document.

    What it does NOT catch is an agent-supplied quote that splits an inline
    delimiter run and leaves the block shape intact -- ``original='ld** and'``
    inside ``**bold** and more`` yields ``**boX more``. The result is still
    VALID markdown, which is the guarantee this codebase makes; it is not
    meaning-preserving, and that residue is deliberate rather than unnoticed.
    """
    loc = locate_source_span(body, original=original, prefix=prefix, suffix=suffix)
    if loc is None:
        return None
    s, e = loc
    candidate = body[:s] + proposed + body[e:]
    # The gate guards against an INLINE-looking edit restructuring the
    # document by accident. An anchor that itself spans a blank line is not
    # that: its author quoted across a block boundary on purpose, and
    # merging two paragraphs is the edit they asked for. Holding them to an
    # unchanged block shape would refuse the whole class.
    if _MULTI_BLOCK.search(original):
        return candidate
    if block_shape(candidate) != block_shape(body):
        return None
    return candidate
