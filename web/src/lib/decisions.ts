import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'

type Decision = components['schemas']['mycelium_core__operations__person_decisions__DecisionOut']

// A person's decision that tasks are not to be done (docs/adr/0102): one
// act for every task given, recorded as the person's, which an agent
// closing one of them cites. The server refuses it to an agent.
export async function decideWontfix(
  taskIds: string[],
  reason: string,
): Promise<{ decision?: Decision; error?: string }> {
  const { data, error } = await api.POST('/tasks/decisions', {
    params: { header: workspaceHeader() },
    body: { kind: 'wontfix', task_ids: taskIds, reason: reason.trim() },
  })
  if (error) return { error: errMessage(error) }
  return { decision: data }
}

export type Close = { task_id: string; expected_version: number; state_id: string }

// A person's decision that tasks are not to be done and the close of each
// citing it, as one act (task 774fed68): the server records both or
// neither, so a refused close leaves no decision behind. The raw error and
// status go back for the caller to word as a refused move, and
// ``params.task_id`` names the task refused when there were several.
export async function decideAndClose(closes: Close[], reason: string) {
  const { data, error, response } = await api.POST('/tasks/decisions/close', {
    params: { header: workspaceHeader() },
    body: { kind: 'wontfix', closes, reason: reason.trim() },
  })
  return { data, error, status: response.status }
}

// A person withdraws a decision (docs/adr/0102): once, and for good. A
// revoked decision closes nothing; the server refuses it to an agent.
export async function revokeDecision(
  decisionId: string,
): Promise<{ decision?: Decision; error?: string }> {
  const { data, error } = await api.POST('/tasks/decisions/revoke', {
    params: { header: workspaceHeader() },
    body: { decision_id: decisionId },
  })
  if (error) return { error: errMessage(error) }
  return { decision: data }
}
