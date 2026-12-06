import { readsEconomics } from '../lib/workspaceChoice'
import { useMyWorkspace } from './useMyWorkspace'
import { useAdminMode, useWorkspaceRole } from './useSession'

/** Whether the person, as they are acting now, reads the workspace's
 * economic data (see `readsEconomics`). `null` while the membership is
 * still loading, so a caller can wait instead of flashing a refusal. */
export function useReadsEconomics(): boolean | null {
  const { ws } = useMyWorkspace()
  const requested = useWorkspaceRole()
  const adminOn = useAdminMode()
  if (!ws) return null
  return readsEconomics(ws.my_role ?? 'member', requested, adminOn)
}
