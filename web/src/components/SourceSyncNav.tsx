import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { api, workspaceHeader } from '../api/client'
import type { components } from '../shared'
import { Icon } from './NavIcon'

// The left menu's "Sync <source>" (docs/adr/0097): one small button under
// Notes per pull connector of the person's that can read now, i.e. not
// revoked and reading through a connection that is active. It does what
// "Sync now" does on the connector's row in Settings, and says the same
// three things: asked, running, done.
//
// It reads the connectors once when the shell mounts (a workspace switch
// remounts it). The Plaud logo is not in the repository, and a third party's
// mark is not drawn here: the icon is a neutral recorder.

type Connector = components['schemas']['IngestConnectorOut']
type Connection = components['schemas']['McpConnectionOut']
type Adapter = components['schemas']['SourceAdapterOut']
type Phase = 'queued' | 'running' | 'done' | 'failed'

/** How often, and how many times per ask, a pending sync is re-read. */
const POLL_MS = 3000
const POLL_LIMIT = 100

/** The pull connectors that can read now, with the label of their adapter. */
function syncable(
  connectors: Connector[],
  connections: Connection[],
  adapters: Adapter[],
): { connector: Connector; label: string }[] {
  const active = new Set(connections.filter((c) => c.status === 'active').map((c) => c.id))
  return connectors
    .filter(
      (c) =>
        c.mode === 'pull' &&
        !c.revoked_at &&
        c.mcp_connection_id != null &&
        active.has(c.mcp_connection_id),
    )
    .map((c) => ({
      connector: c,
      label: adapters.find((a) => a.name === c.adapter)?.label ?? c.adapter ?? c.name,
    }))
}

/** The connectors, and those of them that can read now. Null when a read
 *  failed: the menu must never fail because a settings read did. */
async function read(): Promise<{
  connectors: Connector[]
  rows: { connector: Connector; label: string }[]
} | null> {
  try {
    const params = { header: workspaceHeader() }
    const [cs, ms, as] = await Promise.all([
      api.GET('/ingest-connectors', { params }),
      api.GET('/mcp-connections', { params }),
      api.GET('/source-adapters', { params }),
    ])
    if (!cs.data || !ms.data) return null
    return { connectors: cs.data, rows: syncable(cs.data, ms.data, as.data ?? []) }
  } catch {
    return null
  }
}

export function SourceSyncNav() {
  const { t } = useTranslation()
  const [rows, setRows] = useState<{ connector: Connector; label: string }[]>([])
  const [phase, setPhase] = useState<Record<string, Phase>>({})
  const [polls, setPolls] = useState(0)

  useEffect(() => {
    let live = true
    void read().then((r) => {
      if (live && r) setRows(r.rows)
    })
    return () => {
      live = false
    }
  }, [])

  // While an ask is pending, re-read until the server says it ran.
  const pending = Object.entries(phase).filter(([, p]) => p === 'queued' || p === 'running')
  useEffect(() => {
    if (pending.length === 0 || polls >= POLL_LIMIT) return
    const timer = window.setTimeout(() => {
      void read().then((r) => {
        const all = r?.connectors
        if (r) setRows(r.rows)
        if (all) {
          setPhase((cur) => {
            const next = { ...cur }
            for (const [id, p] of Object.entries(cur)) {
              if (p !== 'queued' && p !== 'running') continue
              const c = all.find((x) => x.id === id)
              if (!c) continue
              if (c.sync_running) next[id] = 'running'
              else if (!c.sync_requested_at)
                next[id] = c.last_sync_outcome === 'failed' ? 'failed' : 'done'
            }
            return next
          })
        }
        setPolls((n) => n + 1)
      })
    }, POLL_MS)
    return () => window.clearTimeout(timer)
  }, [pending.length, polls])

  async function onSync(id: string) {
    setPhase((cur) => ({ ...cur, [id]: 'queued' }))
    setPolls(0)
    try {
      const res = await api.POST('/ingest-connectors/{connector_id}/sync', {
        params: { header: workspaceHeader(), path: { connector_id: id } },
      })
      if (res.error) setPhase((cur) => ({ ...cur, [id]: 'failed' }))
      else if (res.data?.state) setPhase((cur) => ({ ...cur, [id]: res.data!.state }))
    } catch {
      setPhase((cur) => ({ ...cur, [id]: 'failed' }))
    }
  }

  if (rows.length === 0) return null
  return (
    <>
      {rows.map(({ connector, label }) => {
        const p = phase[connector.id]
        return (
          <button
            key={connector.id}
            type="button"
            className="nav__sync"
            disabled={p === 'queued' || p === 'running'}
            onClick={() => void onSync(connector.id)}
          >
            <Icon name="recorder" />
            {t('sourceSync.label', { source: label })}
            {p && <span className="nav__sync-state">{t(`sourceSync.${p}`)}</span>}
          </button>
        )
      })}
    </>
  )
}
