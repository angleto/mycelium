import { headlineRuns } from '../lib/searchSnippet'

// The comment that found a task, under it in a search result (docs/adr/0120).
// Text nodes and <mark> only: see lib/searchSnippet for why the server's
// snippet is never injected as markup.
export function SearchSnippet({ snippet, className }: { snippet: string; className: string }) {
  return (
    <span className={className}>
      {headlineRuns(snippet).map((r, i) =>
        r.hit ? (
          <mark key={i} className="search-snippet__hl">
            {r.text}
          </mark>
        ) : (
          <span key={i}>{r.text}</span>
        ),
      )}
    </span>
  )
}
