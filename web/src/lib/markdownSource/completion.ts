import {
  acceptCompletion,
  autocompletion,
  type Completion,
  type CompletionContext,
  type CompletionResult,
} from '@codemirror/autocomplete'
import { Prec, type Extension } from '@codemirror/state'
import { keymap } from '@codemirror/view'
import { searchCandidates, searchEntities, type AtTarget } from '../mentionSearch'

// The two typeaheads, as CodeMirror completion sources.
//
// They match on what the user TYPES, and insert the written reference of
// ADR-0096, so a body reads the same whoever wrote it, person or agent:
//   `@query`       -> `@<8 hex>` for a task or a note, `@handle` for a person
//   `@task:query`  -> `@task:<8 hex>` (and `@note:`, `@tag:`, `@user:handle`):
//                     the type the writer typed is kept, since writing it is
//                     how a reference says which kind it names
//   `[[query`      -> `@<8 hex>`
// A tag is offered only after `@tag:`: an untyped code names a task or a
// note, so a tag inserted untyped would be a broken reference.
//
// Each inserts a trailing space so typing continues after the reference.

/**
 * What opens the `@` typeahead: an at-sign at a word boundary, an optional
 * type, and a free-text query up to the caret. A space ends it -- an
 * unterminated `@` mid-sentence must not keep matching the rest of the
 * paragraph.
 */
export const MENTION_TRIGGER = /(?:^|[\s(])@(?:(task|note|tag|user):)?([^\s@:]*)$/i
/** What opens the `[[` typeahead: the double bracket plus a query. */
export const ENTITY_TRIGGER = /\[\[([^\]\n]*)$/

/** The 8-digit code of an id: what a reference carries. */
function code8(id: string): string {
  return id.replace(/-/g, '').slice(0, 8).toLowerCase()
}

/** What an `@` completion inserts: the reference as ADR-0096 writes it. */
export function mentionCompletion(
  kind: AtTarget,
  id: string,
  label: string,
  typed: AtTarget | null = null,
): Completion {
  let ref: string
  if (kind === 'user') ref = typed ? `@user:${id}` : `@${id}`
  else if (kind === 'tag') ref = `@tag:${code8(id)}`
  else ref = typed ? `@${kind}:${code8(id)}` : `@${code8(id)}`
  return { label, detail: kind, apply: ref + ' ' }
}

export async function mentionSource(ctx: CompletionContext): Promise<CompletionResult | null> {
  const match = ctx.matchBefore(MENTION_TRIGGER)
  if (!match) return null
  const m = MENTION_TRIGGER.exec(match.text)
  if (!m) return null
  const typed = m[1] ? (m[1].toLowerCase() as AtTarget) : null
  const query = m[2] ?? ''
  // Without an explicit request, wait for something to search on: firing on
  // a bare `@` would query the whole workspace on every at-sign typed in
  // prose ("scrivimi @ domani"). A typed `@task:` is a request already.
  if (!ctx.explicit && !typed && query.length < 1) return null
  const items = await searchCandidates(query, typed)
  if (ctx.aborted) return null
  return {
    // The replaced range starts at the `@`, not at the character the regex
    // needed for its left boundary.
    from: match.to - query.length - (typed ? typed.length + 1 : 0) - 1,
    options: items.map((c) => mentionCompletion(c.kind, c.id, c.label, typed)),
    // NO CLIENT-SIDE FILTER, and this is the difference between a working
    // typeahead and a silent one. CodeMirror otherwise re-filters the
    // options against the text between `from` and the caret -- which here
    // starts at the `@`, so it would try to fuzzy-match `@fi` against a task
    // called `Fix it`, find no `@` in the label, and show nothing at all.
    // The search already ranked these server-side.
    filter: false,
    // Re-query as the user keeps typing rather than reusing the first
    // answer: the result set is the server's, and it changes.
    validFor: undefined,
  }
}

export async function entitySource(ctx: CompletionContext): Promise<CompletionResult | null> {
  const match = ctx.matchBefore(ENTITY_TRIGGER)
  if (!match) return null
  const query = ENTITY_TRIGGER.exec(match.text)?.[1] ?? ''
  const items = await searchEntities(query)
  if (ctx.aborted) return null
  return {
    from: match.to - query.length - 2,
    options: items.map((c) => ({
      label: c.label,
      detail: c.kind,
      apply: `@${code8(c.id)} `,
    })),
    // Same reason as above: the typed text starts with `[[`.
    filter: false,
    validFor: undefined,
  }
}

/** The `@` and `[[` typeaheads. */
export function markdownCompletion(): Extension {
  return [
    autocompletion({
      override: [mentionSource, entitySource],
      // The editor is a writing surface: completions are asked for, never
      // pushed. `activateOnTyping` stays on because both sources need an
      // explicit trigger character before they return anything at all.
      activateOnTyping: true,
      closeOnBlur: true,
      icons: false,
    }),
    // Enter has to ACCEPT an open completion, and that needs the highest
    // precedence rather than the default completion keymap's: `markdown()`
    // binds Enter at HIGH precedence for list continuation, so with the
    // ordinary binding the popup opened, the arrow keys moved through it,
    // and Enter inserted a newline instead of picking anything.
    //
    // `acceptCompletion` returns false when no completion is open, so this
    // is inert the rest of the time and Enter still continues a list.
    Prec.highest(keymap.of([{ key: 'Enter', run: acceptCompletion }])),
  ]
}
