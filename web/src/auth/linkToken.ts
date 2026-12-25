import { useLocation } from 'react-router-dom'

/** The token of a mailed link (``/reset-password#token=...``). The server puts
 *  it in the fragment, which the browser never sends, so it is in no access log.
 *  A token in the query is not read: it was already written in one. */
export function useLinkToken(): string {
  return new URLSearchParams(useLocation().hash.slice(1)).get('token') ?? ''
}
