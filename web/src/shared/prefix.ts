// Resolving an 8-hex entity code, as a contract rather than a client.
//
// Notes and roadmap text refer to tasks and notes by a UUID prefix in
// backticks (`91cf6aaa`). The markdown renderer turns those into
// clickable chips, the short URLs /t/:prefix and /n/:prefix resolve
// them, the command palette opens them, and the extension's panel does
// all three from outside the app. Every one of those callers builds the
// same request and must agree on the same two things: what counts as a
// code-shaped input, and what perimeter the question is asked in.
//
// TWO INTENTS, one endpoint (task d12f6217). Resolving an id -- a chip,
// a short URL, the panel's code branch -- asks "what entity IS this?",
// and the answer must not depend on whether the entity sits on the
// archive shelf: those callers pass RESOLVE_ID and render the state the
// match reports. Offering a LIST of candidates (the mention picker) asks
// "what may I link to from here?", and keeps the endpoint's default,
// which is the perimeter GET /notes and GET /tasks show. The flag is
// therefore never a detail of the fetch; it is which of the two
// questions the caller is asking, which is why it is spelled out at
// every call site instead of defaulted.
//
// The cache key includes the perimeter for the same reason: the same
// prefix asked as two different questions has two different answers,
// and one cache entry for both would let the narrower question serve
// the wider one's result.
//
// Pure by contract: this directory is compiled into more than one
// package and must import nothing. The transport, the cache and the
// tenant-change invalidation belong to each client.

/** What the endpoint can name. A memory only for a request that asks for it:
 *  a list of things to open or to link to is of tasks and notes, and is what
 *  the types below default to. */
export type LookupKind = 'task' | 'note' | 'memory'

export interface LookupMatch<K extends LookupKind = 'task' | 'note'> {
  kind: K
  id: string
  title: string | null
  state_name: string | null
  is_terminal: boolean | null
  is_archived: boolean
  is_deleted: boolean
  route_url: string
  /** 'proposed' or 'declined' for a garden proposal (``route_url`` is then
   *  its review reading view), 'approved', or null. */
  review_state?: string | null
}

export interface LookupOut<K extends LookupKind = 'task' | 'note'> {
  prefix: string
  matches: LookupMatch<K>[]
}

export interface LookupOpts<K extends LookupKind = 'task' | 'note'> {
  kinds?: readonly K[]
  /** Resolve entities on the archive shelf too. They come back with
   *  ``is_archived: true``, so the caller can (and should) show it. */
  includeArchived?: boolean
  /** Resolve garden proposals too, pending or declined (ADR-0075). They
   *  come back with their ``review_state`` and a ``route_url`` on the
   *  review reading view, the one place they are read. A code a person
   *  pastes must find what it names; a list of things to link to must not
   *  offer what is not in the memory. */
  includeGated?: boolean
}

/** The perimeter for "what entity is this id?": the archive shelf must
 *  not hide an entity from its own identifier. Spread it
 *  (``{...RESOLVE_ID, kinds: [...]}``) so every resolution call site
 *  says which question it is asking instead of leaning on a default. */
export const RESOLVE_ID: LookupOpts = { includeArchived: true, includeGated: true }

// A bare hex run, or a hyphenated one up to a full UUID. Anchored at
// both ends on a hex digit so a trailing hyphen from a half-typed UUID
// does not read as a code and fire a lookup for something nobody asked
// for.
const HEX_PREFIX_RE = /^[0-9a-f][0-9a-f-]{2,34}[0-9a-f]$/i

const FULL_UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export function isPrefixCandidate(raw: string): boolean {
  return HEX_PREFIX_RE.test(raw.trim().toLowerCase())
}

export interface ParsedPrefixQuery {
  prefix: string
  kind: LookupKind | null
}

/** Parse a pasted or typed ID reference such as ``b1455d31``, ``@b1455d31``,
 *  ``b1455d31.``, ``@b1455d31.``, ``@task:b1455d31,`` or ``note:b1455d31)``.
 *  Returns the bare lowercase hex prefix and optional kind filter, or null
 *  when the input is not an entity code. */
export function parsePrefixQuery(raw: string): ParsedPrefixQuery | null {
  let s = raw.trim().toLowerCase()
  s = s.replace(/^[([{"'«`]+/, '').replace(/[.,;:!?)\]}"'»`]+$/, '')
  if (s.startsWith('@')) s = s.slice(1)
  let kind: LookupKind | null = null
  const km = /^(task|note|memory):(.*)$/.exec(s)
  if (km) {
    kind = km[1] as LookupKind
    s = km[2] ?? ''
  }
  if (!HEX_PREFIX_RE.test(s)) return null
  return { prefix: s, kind }
}

export function isFullUuid(raw: string): boolean {
  return FULL_UUID_RE.test(raw.trim())
}

/** ``${prefix}|${kinds}|${perimeter}``. Kinds are sorted so that a
 *  caller writing ['note','task'] and one writing ['task','note'] share
 *  an entry instead of paying twice for one answer. */
export function lookupCacheKey(prefix: string, opts: LookupOpts<LookupKind> = {}): string {
  const kinds = opts.kinds
  const k = kinds && kinds.length ? [...kinds].sort().join(',') : 'task,note'
  return `${prefix.trim().toLowerCase()}|${k}|${opts.includeArchived ? 'a' : ''}${opts.includeGated ? 'g' : ''}`
}

/** The request path, relative to the API root. Built here so the two
 *  clients cannot disagree about the parameter names, and encoded
 *  because a prefix is user input reaching a URL. */
export function lookupPath(prefix: string, opts: LookupOpts<LookupKind> = {}): string {
  const qs = new URLSearchParams()
  if (opts.kinds && opts.kinds.length) qs.set('kinds', [...opts.kinds].join(','))
  if (opts.includeArchived) qs.set('include_archived', 'true')
  if (opts.includeGated) qs.set('include_gated', 'true')
  const q = qs.toString()
  return `/lookup/${encodeURIComponent(prefix.trim().toLowerCase())}${q ? `?${q}` : ''}`
}

// ------------------------------------------------------------- @ (ADR-0096)
//
// The written reference: `@` and an entity code, optionally typed
// (`@7d101690`, `@task:7d101690`, `@note:<full uuid>`, `@tag:<id>`,
// `@memory:<id>`). The
// server's reader is core/src/mycelium_core/services/reference_extract.py
// (``_AT_RE``); the two read the shared corpus fixtures/body_references.json
// and a disagreement is a failing test on either side.
//
// This function reads plain TEXT. Which text is prose -- not code, not a link
// label or destination, not a URL -- is the caller's parser's business; the
// boundaries below are the part of the rule a parser does not see:
//   * the `@` must not follow a word character, a dot, a slash or another
//     `@` (`name@cafe1234.com` is an address);
//   * the code must not run on into a longer hex, word or dashed token.

export type AtKind = 'task' | 'note' | 'tag' | 'memory'

/** The question a written reference asks: what its code names, among the kind
 *  written or, untyped, among all those a code may name. A tag is resolved
 *  from the workspace's list and not here. */
export function referenceLookup(kind: AtKind | 'user' | null): LookupOpts<LookupKind> {
  const typed = kind === 'task' || kind === 'note' || kind === 'memory'
  return { ...RESOLVE_ID, kinds: typed ? [kind] : ['task', 'note', 'memory'] }
}

export interface AtRef {
  /** Offset of the `@` in the text. */
  start: number
  /** Offset just past the code. */
  end: number
  /** The code, lowercased: an 8-hex prefix, a UUID cut after a group, or a
   *  full UUID. */
  code: string
  /** The type written between `@` and the code, or null. */
  kind: AtKind | null
}

const AT_REF_RE =
  /(?<![0-9a-zA-Z_./@-])@(?:(task|note|tag|memory):)?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{8}(?:-[0-9a-f]{4}){0,3})(?![0-9a-zA-Z_-])/gi

/** Every `@` reference in a run of prose, in order. */
export function findAtRefs(text: string): AtRef[] {
  const out: AtRef[] = []
  for (const m of text.matchAll(AT_REF_RE)) {
    const start = m.index ?? 0
    out.push({
      start,
      end: start + m[0].length,
      // Group 2 is not optional, so it is always set on a match.
      code: (m[2] ?? '').toLowerCase(),
      kind: m[1] ? (m[1].toLowerCase() as AtKind) : null,
    })
  }
  return out
}

/** The written form of a reference, as the completion and the copy button
 *  insert it: the 8-digit code, typed when the writer typed a type. */
export function formatAtRef(id: string, kind: AtKind | null = null): string {
  const code = id.trim().toLowerCase().replace(/-/g, '').slice(0, 8)
  return kind ? `@${kind}:${code}` : `@${code}`
}

/** A person or an agent named in prose: `@handle` or `@user:handle`. */
export interface HandleRef {
  start: number
  end: number
  /** The handle, lowercased. */
  handle: string
  /** Whether `user:` was written. An untyped `@media` that names nobody is
   *  ordinary text; a typed `@user:x` that names nobody is a broken
   *  reference. */
  typed: boolean
}

// The handle charset of core/src/mycelium_core/services/actors.py
// (`[a-z][a-z0-9-]{1,38}[a-z0-9]`). Same left boundary as a code reference;
// on the right a `:` also stops it, or `@task:7d101690` would read as the
// handle `task`.
const HANDLE_REF_RE = /(?<![0-9a-zA-Z_./@-])@(user:)?([a-z][a-z0-9-]{1,38}[a-z0-9])(?![0-9a-zA-Z_:-])/gi
const CODE_SHAPE_RE = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){0,3}(?:-[0-9a-f]{12})?$/i
const TYPE_WORDS = new Set(['task', 'note', 'tag', 'user'])

/** Every `@handle` in a run of prose, in order. A handle never has the shape
 *  of a code (ADR-0096 D4), so a code-shaped match is left to findAtRefs. */
export function findHandleRefs(text: string): HandleRef[] {
  const out: HandleRef[] = []
  for (const m of text.matchAll(HANDLE_REF_RE)) {
    const handle = (m[2] ?? '').toLowerCase()
    if (!handle || CODE_SHAPE_RE.test(handle) || (!m[1] && TYPE_WORDS.has(handle))) continue
    const start = m.index ?? 0
    out.push({ start, end: start + m[0].length, handle, typed: !!m[1] })
  }
  return out
}
