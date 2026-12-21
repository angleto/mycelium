import { useMyWorkspace } from './useMyWorkspace'

/** Whether the person, as they are acting now (the "act as" lever, admin
 * mode), reads the workspace's economic data. The server's answer from
 * `/workspaces/me` (docs/adr/0109), never deduced here: a copy of the
 * rule in the client is a second rule that can drift from the first.
 * `null` while the answer is loading, so a caller can wait instead of
 * flashing a refusal. */
export function useReadsEconomics(): boolean | null {
  const { ws } = useMyWorkspace()
  if (!ws) return null
  return ws.reads_economics ?? false
}
