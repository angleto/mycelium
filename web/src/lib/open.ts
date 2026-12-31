// How a task or a note is opened, everywhere: as a dialog over the page you
// are on, with an address (ADR-0099).
//
// The address is the page's own plus `open=task:<id>` (or `note:<id>`), one
// per dialog, in the order they were opened: a task opened from a note
// opened from the list is `/notes?open=note:<a>&open=task:<b>`. So Back
// closes the dialog on top, a reload or a pasted link opens the same
// dialogs over the same page, and a page's own state (its filters, its
// scroll) is underneath, untouched, when the dialog closes.
//
// Every way of opening goes through here: a click on any in-app link to
// `/tasks/<id>` or `/notes/<id>` (useEntityLinks intercepts them, router
// Links included), a chip's eye, a row, a card, a programmatic open after
// creating something. The address `/tasks/<id>` itself is a redirect to the
// list with the dialog open over it, for old links and new tabs.

export type OpenKind = 'task' | 'note'
export type OpenTarget = { kind: OpenKind; id: string }

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export const OPEN_PARAM = 'open'

/** The comment the top dialog lands on (an annotation id), beside its
 *  `open=`. It belongs to that dialog, so closing it drops the comment. */
export const COMMENT_PARAM = 'comment'

export function formatOpen(t: OpenTarget): string {
  return `${t.kind}:${t.id}`
}

/** One `open` value. A bare id (the older `/notes?open=<id>` deep link)
 *  names a note. */
export function parseOpen(value: string): OpenTarget | null {
  const m = /^(task|note):(.+)$/.exec(value.trim())
  const kind: OpenKind = m ? (m[1] as OpenKind) : 'note'
  const id = (m ? m[2] : value).trim().toLowerCase()
  return UUID.test(id) ? { kind, id } : null
}

/** The dialogs a location's search asks for, in order. */
export function openTargets(search: string): OpenTarget[] {
  const out: OpenTarget[] = []
  for (const v of new URLSearchParams(search).getAll(OPEN_PARAM)) {
    const t = parseOpen(v)
    if (t) out.push(t)
  }
  return out
}

/** The search with one more dialog on top. */
export function searchWith(search: string, t: OpenTarget): string {
  const p = new URLSearchParams(search)
  const open = p.getAll(OPEN_PARAM)
  // The same entity already on top: nothing to add.
  if (open.length && parseOpen(open[open.length - 1])?.id === t.id) return `?${p}`
  p.append(OPEN_PARAM, formatOpen(t))
  return `?${p}`
}

/** The search with one more dialog on top, landing on one of its comments. */
export function searchWithComment(search: string, t: OpenTarget, annotationId: string): string {
  const p = new URLSearchParams(searchWith(search, t))
  p.set(COMMENT_PARAM, annotationId)
  return `?${p}`
}

/** The comment an address asks the top dialog to land on, if any. */
export function linkedCommentId(search: string): string | null {
  const id = new URLSearchParams(search).get(COMMENT_PARAM)?.trim().toLowerCase() ?? ''
  return UUID.test(id) ? id : null
}

/** The search with the top dialog removed. */
export function searchWithoutTop(search: string): string {
  const p = new URLSearchParams(search)
  const open = p.getAll(OPEN_PARAM)
  p.delete(OPEN_PARAM)
  p.delete(COMMENT_PARAM)
  for (const v of open.slice(0, -1)) p.append(OPEN_PARAM, v)
  const s = p.toString()
  return s ? `?${s}` : ''
}

/** The search with every open dialog (and any comment anchor) removed. */
export function searchWithoutAll(search: string): string {
  const p = new URLSearchParams(search)
  p.delete(OPEN_PARAM)
  p.delete(COMMENT_PARAM)
  const s = p.toString()
  return s ? `?${s}` : ''
}

/** The entity an in-app address names: `/tasks/<uuid>` or `/notes/<uuid>`,
 *  with nothing after it. Anything else is a page, and stays a page. */
export function targetOfPath(path: string): OpenTarget | null {
  const m = /^\/(tasks|notes)\/([^/?#]+)\/?$/.exec(path)
  if (!m || !UUID.test(m[2])) return null
  return { kind: m[1] === 'tasks' ? 'task' : 'note', id: m[2].toLowerCase() }
}

// The opener is the host's (EntityDialogs, inside AppShell): it has the
// router. A caller with no router above it (a chip in the editor is its own
// React root) reaches it through here.

type Opener = (t: OpenTarget) => void
let opener: Opener | null = null

export function setOpener(fn: Opener | null): void {
  opener = fn
}

/** Open a task or a note as a dialog over the current page. */
export function openEntity(t: OpenTarget): void {
  if (opener) opener(t)
  else window.location.assign(`/${t.kind}s/${t.id}`)
}

// What a creator already holds about the entity it opens: the task the
// create endpoint returned, so the dialog renders it without a GET that can
// race the create's commit ("Task not found"). Taken once, by the screen.
const seeds = new Map<string, unknown>()

export function seedEntity(id: string, value: unknown): void {
  seeds.set(id, value)
}

export function takeSeed<T>(id: string): T | null {
  const v = seeds.get(id)
  seeds.delete(id)
  return (v as T | undefined) ?? null
}
