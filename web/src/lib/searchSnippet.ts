// The comment that found a task, as a /search row carries it (task
// 5b1d64f0, docs/adr/0120). The server's snippet is a Postgres
// ``ts_headline``: the comment's text with each match between ``<b>`` and
// ``</b>``. It is NOT escaped HTML -- the text is the comment as written --
// so it is never injected as markup: the markers are split out here and the
// rest is rendered as text (components/SearchSnippet).

const MARKER = /(<b>|<\/b>)/

/** Text and highlighted runs of a ts_headline, in order. */
export function headlineRuns(snippet: string): { text: string; hit: boolean }[] {
  const runs: { text: string; hit: boolean }[] = []
  let hit = false
  for (const piece of snippet.split(MARKER)) {
    if (piece === '<b>') hit = true
    else if (piece === '</b>') hit = false
    else if (piece) runs.push({ text: piece, hit })
  }
  return runs
}

type Hit = {
  kind: string
  task_id?: string | null
  comment_id?: string | null
  snippet?: string | null
}

/** The comment snippets of a /search page, by task: only the rows a comment
 *  won (``comment_id`` set) and that carry a snippet. A row the task won on
 *  its own text shows nothing extra, since its title already says why. */
export function commentSnippetsByTask(hits: Hit[]): Map<string, string> {
  const out = new Map<string, string>()
  for (const h of hits) {
    if (h.kind === 'task' && h.task_id && h.comment_id && h.snippet) out.set(h.task_id, h.snippet)
  }
  return out
}
