// The entity whose code the query is comes first (task cf2e1540), in every
// list a search orders: the quick switcher (lib/paletteRows, tier 0), /tasks
// and /notes. A code is a lookup, not a similarity question: the server
// recognises one from 8 hex digits up (services/lookup.py,
// IDENTIFIER_MIN_HEX), and so does this.
const CODE_RE = /^[0-9a-f][0-9a-f-]*[0-9a-f]$/
const CODE_MIN_HEX = 8

export function looksLikeCode(query: string): boolean {
  const s = query.trim().toLowerCase()
  return s.replace(/-/g, '').length >= CODE_MIN_HEX && CODE_RE.test(s)
}

/** ``items`` with those whose id starts with the code ``query`` moved to the
 * front, each group in its own order; unchanged when ``query`` is no code. */
export function leadByCode<T extends { id: string }>(items: T[], query: string): T[] {
  if (!looksLikeCode(query)) return items
  const code = query.trim().toLowerCase()
  const lead = items.filter((x) => x.id.toLowerCase().startsWith(code))
  if (lead.length === 0) return items
  return [...lead, ...items.filter((x) => !x.id.toLowerCase().startsWith(code))]
}
