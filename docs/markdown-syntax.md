# Markdown syntax supported in note and task bodies

Reachable as `help('markdown-syntax')`. Every body in Mycelium (note parts,
task descriptions, checklist items, comments) is markdown, rendered by one
renderer (`web/src/components/Markdown.tsx`) and edited by one editor
(`web/src/components/RichEditor.tsx`). This page says what the two agree on,
so nobody has to find out by trial and error.

## Baseline

CommonMark plus GitHub-flavored extensions: headings, emphasis, lists,
blockquotes, fenced and inline code, tables, task lists (`- [ ]` / `- [x]`),
strikethrough (`~~text~~`), and autolinked URLs written as explicit links.

## Maths

| you write | you get |
| --- | --- |
| `$x_0$`, `$T^t(n) = \dfrac{3^s n + c}{2^t}$` | inline formula (KaTeX) |
| `$$ … $$` | display formula, stacked fractions, sums with limits |
| `x<sub>0</sub>`, `2<sup>t</sup>` | subscript / superscript |
| `x₀`, `n²` | literal Unicode, always works, incomplete alphabet |

LaTeX via KaTeX is the only syntax that produces real formulae. `<sub>` and
`<sup>` are the cheap option for light notation inside prose, and they
round-trip through the visual editor.

A single `$` delimits maths exactly as a backtick delimits code: an opening run
of dollars closes at the next run of the same length, whatever is between, so
`costs $5 and $6` is a formula `5 and ` in both views. Write `\$` for a literal
dollar. Both views apply this one rule, and a test holds them to it.

Not supported, by decision: Pandoc's `^superscript^` and `~subscript~`. A
single `~` collides with GFM strikethrough, and the notation is niche.

## HTML

Only `<sub>` and `<sup>` are interpreted. Every other tag stays literal
text, in the renderer and in the editor alike. There is no raw-HTML mode:
the renderer never receives an HTML string it did not build itself, so a
body cannot inject markup.

## Mycelium-specific

| you write | you get |
| --- | --- |
| `@91cf6aaa` | the chip of the task, note or memory whose id starts with those 8 hex digits; a longer id (more UUID groups, up to the full UUID) works too (ADR-0096) |
| `@task:91cf6aaa`, `@note:91cf6aaa`, `@memory:91cf6aaa`, `@tag:91cf6aaa` | the same, naming only that kind: an id of another kind is a broken reference, shown as written with a wavy underline |
| `@angeloleto`, `@user:angeloleto` | the chip of a person or an agent, by handle, with the display name; an untyped `@word` that is nobody's handle stays text, a typed `@user:` that names nobody is a broken reference |
| `[label](@task:<uuid>)` | the older mention form (ADR-0073), still read; do not write it, write `@` |
| `` `91cf6aaa` ``, `91cf6aaa` | code and text, not a reference: the backticked and bare forms were rewritten to `@` in every stored body on 2026-12-14 and are no longer read (task 17013870) |
| `![name](/attachments/<id>/download)` | the attachment inline: image, audio, video, or text preview |
| `![alt](file.png)` | same, resolved by filename against the note's or task's own attachments |
| ` ```mermaid ` | live diagram, in the reader and in the editor |

Every reference is drawn by one chip, the same in the reader, the visual
editor, a table cell and a comment. The chip stays in the line and wraps with
the text like a word. In the reader and in a comment a click opens the task or
the note the way every one opens (ADR-0099): a dialog over the page you are
on, with its own address, that Back or Esc closes (Cmd/Ctrl-click opens it in
a new tab). In the visual editor a click on the chip puts the caret in it and
shows its source to edit; opening it is the eye. Hovering the chip, or
focusing it with the keyboard, shows a small bar over the text: the eye opens
the dialog, the pin pins a task or a note, and copy puts the reference on the
clipboard as it is written (`@91cf6aaa`, or `@task:91cf6aaa` when typed).
The markdown view always shows the source.

Only the `@` form is a reference. A bare id (`7d101690`) is text and a
backticked one is code: that is what a pasted commit hash or a log line has to
stay. Inside code, a link, a URL or an address (`x@7d101690.com`) the `@` is
not read either. An `@` with a type Mycelium does not know (`@foo:7d101690`)
stays text.

## Verbatim bodies: the storage guarantee

A body is stored as the markdown its author wrote. Nothing on the way in
reformats it: MCP, the CLI, the REST API and imports write the bytes they
were given, and the SPA reads them. Leading indentation, tabs, runs of blank
lines, a two-space hard break and the trailing newline are all markdown, and
all survive.

One rule follows from the fact that a note is a list of **parts**, not a
single string. The flat body (`transcript` in the REST payload, what MCP
`get_note` returns) is the `\n\n` join of every part, and that join is not
invertible: a blank line inside a part reads exactly like a part boundary.
So the flat-body writers (`PATCH /notes/{id}` with `text`, MCP `update_note`,
`mycelium note edit`) accept a body they can express and refuse one they
cannot:

- a note with zero or one part: `text` replaces the body, as always;
- a note with several parts, `text` unchanged: no-op on the parts, so a
  read/modify-nothing/write-back round trip is the identity;
- a note with several parts, `text` changed: **refused** (422,
  `note.body.multipart`). Edit the part you mean through the note-parts
  surface (`PATCH /notes/{id}/parts/{part_id}`, MCP `update_note_part`,
  `mycelium note parts replace`), which knows which part changed.

Refusing rather than collapsing is deliberate: collapsing the parts into one
would cascade-delete every comment and suggestion anchored to the parts that
disappear.

## The editor

**The editor's document IS the markdown.** Reading it is `state.sliceDoc()`
and nothing else: there is no serializer between what you type and what is
stored, and therefore nothing that can be lossy. It never rewrites a byte you
did not type.

There are two VIEWS of that one document, and a button that switches between
them. That is not what there used to be. There used to be two *documents*: a
visual surface holding a document model, and a source surface holding the text.
The visual one could only save what its markdown serializer produced, and that
serializer was not the identity -- measured across 82 constructs it re-flowed
hard-wrapped paragraphs, rewrote `*` and `+` bullets, dropped table alignment,
escaped `[` and `_`, and outright corrupted YAML front matter, footnotes, a
fence containing a ``` run, an escaped `\|` inside a table cell and an
image-only cell. Opening such a body was safe; editing it once was not, and a
notice used to say so.

That surface, that serializer and that notice are gone, and nothing here brings
them back. Both views hold the same string, both read it with `sliceDoc()`, and
switching between them dispatches no document change at all. The toggle is a
view setting: it cannot rewrite a body, and the tests say so per fixture.

`web/test/markdown-corpus/` holds one fixture per construct that used to
break, and `pnpm test` asserts that every one of them comes back out of the
editor exactly as it went in -- in a real, mounted editor in the rendered view,
and again after the view is switched and switched back. There is no allowlist
of known-lossy cases: a fixture that cannot round-trip is a bug. The corpus
runs in the `web` CI job, needs no backend, and takes about two seconds.

The one stated limit is line endings. A uniformly-LF body and a uniformly-CRLF
body are both exact. A body that MIXES the two displays correctly and writes
nothing when opened, but normalises to LF on the first edit: pinning CRLF for
such a body would make CodeMirror split on `\r\n` only, collapsing the whole
document into a single line with no block structure at all.

### Two views, one document

The switch is the leftmost pair of buttons in the toolbar, next to the
show/hide toggle: `¶` while you are in the rendered view, `md` while you are in
markdown. It stays where you put it, across editors and across sessions, and it
is one setting for every editor on the page.

**Markdown** is a text editor. Monospace, syntax highlighting, nothing hidden
and nothing replaced: what is on screen is the file. This is the view to use
for a construct the rendered one does not draw, and for an annotation anchored
inside markup.

**Rendered** draws the document. Markup recedes except on the CONSTRUCT your
caret is in: put the caret in a bold word and that word's `**` come back while
the rest of the paragraph stays rendered. Move away and it renders again. So
you are always editing markdown, never a rendering of it, without the whole
line flipping to markup around you.

(That last part is what changed. The scope used to be the LINE, so clicking
anywhere in a paragraph brought back every `**`, every `[` and every `](url)`
on it at once, and the text jumped. Per construct, only the two or three
characters next to the caret ever appear.)

Whole blocks get a real preview: a ` ```mermaid ` fence renders as its
diagram, a `$$ … $$` block as the typeset formula, an `![alt](…)` embed as the
picture, and a setext underline folds into the heading above it. **Click any
of them to get its source back**, edit it, and click away. That is also how
you edit an image's alt text. For a diagram and a formula the preview stays
visible *underneath* the source while you edit it, because writing either of
them blind is not writing them.

A GFM table is a grid you write in (ADR-0098). Its lines stay in the editor,
drawn as aligned columns with the header on top and the delimiter row folded
away, a long cell wrapping inside its column, and you click into a cell and type, with bold, links, formulas and `@` references
drawn in the cell as in a paragraph. A keystroke changes the cell you are in
and nothing else: the pipes, the line breaks between rows and the delimiter row
cannot be deleted, a `|` you type becomes `\|` (the only way a cell holds
one), a line break you paste becomes a space, and no other row is touched, so
its padding and its spacing stay as they were. What the editor takes for a
table, and for its cells, is what the read view draws. Rows, columns, deleting the
table and re-aligning it are the table buttons. Up and Down move along a
column, Enter goes to the cell below and in the last row adds a row, and a
link in a cell opens on a click. In the markdown view a table is plain text
again, with no guard, for anything the grid will not do.

A diagram or an image is often too dense to read at column width, so each one
carries a corner button (⤢, shown on hover, always shown on a touch screen)
that opens it full screen in the image viewer. There you zoom with the wheel,
a pinch, the − / + buttons or the `+` `-` keys, pan by dragging or with the
arrow keys, go back to the whole picture with Fit (`0`) or to natural size
with 1:1 (`1`), and double-click to zoom in on a point or back out. A diagram
downloads as SVG or as PNG (drawn at 2x, on the surface colour of the theme it
was shown in), an image as its original file. Pressing the button does not
reveal the source, so you can look at a diagram closely and still edit its
markdown by clicking the diagram itself. In the read view (the garden reader)
a click on the diagram or the image opens the viewer directly, since there is
no source to reveal; an image that is also a link follows the link instead,
and the corner button is still there. The Attachments panel opens images in
the same viewer.

The whole thing is decorations. It dispatches no document change, which is what
the tests assert first.

### What the rendered view does not do

Honest limits, so you do not have to find them by trial:

- **The construct you are editing shows its markup.** That is the design, not a
  leak. Hiding it unconditionally was measured and is worse: `x **bold*` really
  is *italic* for one keystroke while you type `x **bold**`, so the line would
  shrink and shift mid-word, and Backspace next to an invisible delimiter
  deletes half a pair and makes characters *appear*.
- **`B`, `I`, `S` and `` ` `` with no selection wrap the word under the caret**,
  and refuse when there is no word there. They used to write the two
  delimiters with nothing between them, and an empty pair is not emphasis:
  `****` mid-line is four literal asterisks, and on a line of its own it is a
  horizontal rule.
- **Bullets, numbers and task boxes are never hidden**, and Enter behaves like
  Enter in a text editor. Type the next `- ` yourself.
- **You cannot type inside a rendered diagram or formula.** Click it, edit
  the markdown that appears, click away. (A table is a grid you type in.)
- **A selection across table cells shows the table's markdown**, pipes and
  delimiter row included, for as long as it lasts: what you select is then
  what you delete or copy. With the caret in a cell, or a selection inside one
  cell, the table stays a grid.
- **A table wider than the page does not scroll sideways**: its columns share
  the width, and a long cell wraps inside its column. A table inside a
  blockquote or a list item is not drawn as a grid and stays markdown; Tab and
  the table buttons work on it.
- **An inline formula `$ … $` is typeset in place**, also when it wraps across
  a line break, and shows its TeX while the caret is in it.
- **A `$$` block inside a blockquote or a list item is not previewed** as a
  display formula in the editor (the read view typesets it); its TeX stays
  visible. That is the block layer's scanner, task de75defd.
- **A line holding only `$$ … $$` is a display formula in the editor and an
  inline one in the read view.** Put `$$` on lines of their own for a display
  formula that both views agree on. Which of the two is right is task de75defd.
- **There is no HTML-to-markdown paste, and there will not be one.** The
  clipboard is read as plain text in both views, so a table copied from a
  browser arrives as tab-separated text. A converter is a serializer, and this
  editor exists to have none.
- **Reference links (`[a][ref]`, `[b][]`, `[c]`), footnote references and
  footnote definitions stay literal**, as does anything else in brackets that
  is not `[label](destination)` -- `array[0]` included. Their meaning lives in
  a definition the editor does not resolve, and the reader prints them
  literally too.
- **YAML front matter is not recognised, here or in the reader.** To
  CommonMark a leading `---` is a thematic break and `title: x` above another
  `---` is a heading, and that is what both surfaces draw. Telling front
  matter apart from a document that merely opens with a rule is not decidable
  from the text, and making the editor guess would put it at odds with the
  reader, which is the one thing the preview must never be. Recognising it is
  a change to *both* surfaces, not to this one.
- **Deleting across a construct's boundary is not repaired.** Select `o** y` in
  `x **foo** y` and delete and you get `x **fo`: unbalanced, and therefore
  fully visible, so you can see what you did. Repairing it would mean either
  deleting text you did not select or restoring a delimiter you did.
- One construct deliberately keeps its source everywhere: an autolink
  (`<https://…>`), which is all URL, so hiding the destination would leave an
  empty line with no label to put in its place.

### The toolbar

Every formatting button is a transformation of the source: `B` inserts `**`,
`H2` puts `## ` on each selected line, the list buttons switch marker kind
instead of stacking one on top of another, and the link button escapes the
brackets in the label it wraps -- the ones that were not escaped already, so
pressing it twice writes what pressing it once did. Undo and redo are the
editor's own.

With no selection, `B`, `I`, `S` and `` ` `` take the word under the caret.
Pressed inside a word they already cover, they take the wrapping off, reading
the construct from the parser rather than from the characters either side: `**`
is a *run* of two asterisks, so "is there a `*` before and after" said yes
inside a bold word and the italic button used to eat one from each end.

A button **refuses**, and now says so, rather than guessing: when its range
crosses a blank line (one pair of `**` cannot wrap two paragraphs), when it
lands inside a code fence or a table's delimiter row where those characters
would not be markup, when a link label would span two lines, or when there is
no word under the caret to wrap. The refusal used to be silent, which in the
rendered view is indistinguishable from a broken button.

A table's columns are re-aligned only when you press the re-align button:
nothing reformats a table you are merely editing, because rewriting bytes
nobody typed is the thing this editor exists not to do. When you do press it,
an escaped `\|` inside a cell stays escaped -- unescaping it split the cell and
destroyed the last one in the row, which is the same corruption the retired
serializer shipped.

Tab and Shift-Tab move between table cells, and do nothing anywhere else, so
the key keeps its usual meaning outside a table.

### Typeaheads and pasting

`@` followed by a title (or an id) searches this workspace's tasks, notes
and people and inserts `@91cf6aaa`, or `@handle` for a person. Typing a type
first restricts the search to it and keeps it in what is inserted:
`@task:roadmap` offers only tasks and inserts `@task:91cf6aaa`; `@tag:` is
the way to cite a tag, which an untyped reference cannot name. `[[` followed
by a title or an id inserts `@91cf6aaa` as well.

Pasting markdown source works: the document IS the text, so a reference, a
table or a whole document lands as itself. (The visual editor took a pasted
`![name](/attachments/…)` as literal text and escaped it on the way out, so
the stored body held `!\[name\](…)` and readers saw the characters instead of
the image.) Pasting a URL over a selection wraps it as a link, and pasting or
dropping an image file uploads it.

### Comments and suggestions

Their anchor is the markdown SOURCE: select `**importante**` and that is what
gets quoted, struck and spliced. A selection is grown so it never covers one
delimiter of a pair without the other, since half a delimiter is markup with
nothing to close it; a selection covering neither is left alone, because
commenting on just the word inside a bold run is the ordinary thing to want.

Annotations written by the retired visual editor quoted a RENDERED projection
instead. Migration 0099 converted every one it could; the rest stay listed in
the panel, unpainted, rather than being drawn over a passage nobody chose.

One limit, and its way out: in the rendered view an annotation whose passage
sits inside a block drawn as a widget (a diagram, a formula) or entirely inside
markup (a link's destination) is not highlighted, because there is no text on
screen to highlight. It is still there and still accepts. The panel's "go to
text" now moves the caret there, which brings the source back; and the markdown
view paints every one of them, including the ones inside a diagram that the
rendered view cannot.
