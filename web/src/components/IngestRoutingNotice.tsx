import { useTranslation } from 'react-i18next'
import type { components } from '../shared'

// What the router of the inbound connector that delivered a note decided
// about it (docs/adr/0107), and the one move that reverses or confirms it.
// The move goes through the note's own project change, which is what records
// it as feedback for the router's next evaluation: nothing here writes the
// decision itself.

type Routing = components['schemas']['NoteRoutingOut']
type Project = components['schemas']['ProjectOut']

export function IngestRoutingNotice({
  routing,
  projects,
  currentProjectId,
  onMove,
}: {
  routing: Routing
  projects: Project[]
  currentProjectId: string | null | undefined
  onMove: (projectId: string | null) => void
}) {
  const { t } = useTranslation()
  const name = (id: string | null | undefined) =>
    id ? (projects.find((p) => p.id === id)?.name ?? id) : t('notes.routing.noProject')
  const connector = routing.connector_name
  const from = name(routing.fallback_project_id)

  let line: string
  if (routing.state === 'pending') line = t('notes.routing.pending', { connector })
  else if (routing.state === 'routed')
    line = t('notes.routing.routed', { connector, from, to: name(routing.suggested_project_id) })
  else if (routing.state === 'kept') line = t('notes.routing.kept', { connector, from })
  else line = t('notes.routing.skipped', { connector })

  // A routed note goes back to where it arrived (no project, when the
  // connector had no default); a kept one to the project the router would
  // have chosen. Neither is offered once the note is there.
  let target: string | null | undefined
  if (routing.state === 'routed') target = routing.fallback_project_id ?? null
  else if (routing.state === 'kept' && routing.suggested_project_id)
    target = routing.suggested_project_id
  const offer = target !== undefined && target !== (currentProjectId ?? null)

  return (
    <div className="hint" role="status">
      <p>
        {line}
        {routing.reason && <> ({t(`notes.routing.reasons.${routing.reason}`)})</>}
        {routing.state === 'kept' && routing.suggested_project_id && (
          <> {t('notes.routing.suggested', { project: name(routing.suggested_project_id) })}</>
        )}
      </p>
      {routing.score != null && routing.margin != null && (
        <p className="muted">
          {t('notes.routing.detail', {
            score: routing.score.toFixed(2),
            margin: routing.margin.toFixed(2),
            model: routing.model ?? '',
          })}
        </p>
      )}
      {offer && (
        <button type="button" className="btn--sm" onClick={() => onMove(target ?? null)}>
          {routing.state === 'routed'
            ? t('notes.routing.moveBack', { project: name(target) })
            : t('notes.routing.moveTo', { project: name(target) })}
        </button>
      )}
    </div>
  )
}
