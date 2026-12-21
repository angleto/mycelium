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
