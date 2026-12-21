import { useTranslation } from 'react-i18next'

import type { components } from '../shared'

// A sentence that holds texts somebody else wrote: a title, a reason, a
// session's label. Each of those is a <bdi> of its own, and the sentence
// around them keeps the direction of the interface's language. Drawing the
// sentence in one <bdi> gave it the direction of its first letter: with a
// Hebrew title for the predecessor of a wait the successor came first and
// the arrow read backwards (task 5f5e8241, measured in Chrome on
// 2026-12-21).

type Piece = components['schemas']['SaidOut']

/** A sentence the server sends in pieces. */
export function Said({ pieces }: { pieces: Piece[] }) {
  const { i18n } = useTranslation()
  return (
    <span dir={i18n.dir()}>
      {pieces.map((p, i) => (p.theirs ? <bdi key={i}>{p.text}</bdi> : <span key={i}>{p.text}</span>))}
    </span>
  )
}

/** A text the server wrote as characters, for a message too: each name in
 *  it that could reorder the sentence stands between isolate marks. Here
 *  the element isolates, so the marks are left out: copied with the text
 *  into a search they found nothing (measured on PostgreSQL's text search
 *  and on ILIKE, 2026-12-21). */
export function Written({ text }: { text: string }) {
  const pieces: Piece[] = []
  let depth = 0
  let from = 0
  const take = (to: number, theirs: boolean) => {
    if (to > from) pieces.push({ text: text.slice(from, to), theirs })
    from = to + 1
  }
  for (let i = 0; i < text.length; i++) {
    if (/[\u2066-\u2068]/.test(text[i])) {
      if (depth === 0) take(i, false)
      depth += 1
    } else if (text[i] === '\u2069' && depth > 0) {
      depth -= 1
      if (depth === 0) take(i, true)
    }
  }
  // An isolate left open isolates to the end, as a browser reads it.
  take(text.length, depth > 0)
  return <Said pieces={pieces} />
}

// The marks a quoted text stands between, and their like. The server does
// the same to a text it quotes (services/shown_text.py).
const QUOTES = /["\u201c-\u201f\u00ab\u00bb]/g

/** A sentence of the catalogue. ``say`` translates it with what it is
 *  given in place of each text of ``theirs``: a marker, so that no text of
 *  theirs is ever part of the string that is taken apart. A text cannot
 *  close the quotation marks the sentence puts around it. */
export function Worded<K extends string>({
  say,
  theirs,
}: {
  say: (marks: Record<K, string>) => string
  theirs: Record<K, string>
}) {
  const names = Object.keys(theirs) as K[]
  const marks = Object.fromEntries(names.map((n, i) => [n, `\ue000${i}\ue001`])) as Record<K, string>
  const pieces = say(marks)
    .split(/\ue000(\d+)\ue001/)
    .map((text, i) =>
      i % 2 === 0 ? { text, theirs: false } : { text: theirs[names[Number(text)]].replace(QUOTES, "'"), theirs: true },
    )
  return <Said pieces={pieces.filter((p) => p.text !== '')} />
}
