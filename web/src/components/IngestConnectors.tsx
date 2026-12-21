import { useEffect, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'
import { ingestEndpointUrl } from '../lib/ingest'
import { IngestOAuthGrants } from './IngestOAuthGrants'
import { TagPicker } from './TagPicker'

// Settings -> Connections -> Inbound connectors (docs/adr/0086).
//
// A connector is how an external system (a Zapier zap, a script) sends notes
// and tasks into this workspace with a key of its own. It writes as the person
// who creates it. The key is shown once, at create and at rotate; the list only
// ever shows its non-secret prefix.
//
// A pull connector (docs/adr/0097) has no key: Mycelium reads, through a
// source adapter, from an external source the person connected (the panel
// above, docs/adr/0095). Its row shows the last sync and a "Sync now".

type Connector = components['schemas']['IngestConnectorOut']
type ConnectorCreated = components['schemas']['IngestConnectorCreateOut']
type Kind = components['schemas']['IngestKind']
type Tag = components['schemas']['TagOut']
type Mode = components['schemas']['IngestConnectorMode']
type Interval = components['schemas']['SyncInterval']
type Source = components['schemas']['McpConnectionOut']
type Adapter = components['schemas']['SourceAdapterOut']

const INTERVALS: Interval[] = ['15m', '30m', 'hourly', '3h', '6h', '12h', 'daily', 'manual']

const KINDS: Kind[] = ['note', 'task']

// A connector's two tag lists (docs/adr/0092): generic tags only, applied
// when an item is created and never after.
type TagList = 'default_tag_ids' | 'unplaced_tag_ids'
const TAG_LISTS: TagList[] = ['default_tag_ids', 'unplaced_tag_ids']

function thrownMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

/** How often, and how many times per ask, a pending sync is re-read. */
const SYNC_POLL_MS = 3000
const SYNC_POLL_LIMIT = 100

export function IngestConnectors() {
  const { t } = useTranslation()
  const [rows, setRows] = useState<Connector[]>([])
  const [projects, setProjects] = useState<Tag[]>([])
  const [generic, setGeneric] = useState<Tag[]>([])
  const [pending, setPending] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [tick, setTick] = useState(0)

  const [sources, setSources] = useState<Source[]>([])
  const [adapters, setAdapters] = useState<Adapter[]>([])
  const [mode, setMode] = useState<Mode>('push')
  const [sourceId, setSourceId] = useState('')
  const [adapter, setAdapter] = useState('')
  const [syncInterval, setSyncInterval] = useState<Interval>('hourly')
  const [typeFromSpeakers, setTypeFromSpeakers] = useState(true)
  // The push connector this one takes over (docs/adr/0097, decision 9).
  const [replaces, setReplaces] = useState('')
  // What "Sync now" answered, per connector, until the next reload shows it.
  const [asked, setAsked] = useState<Record<string, 'queued' | 'running'>>({})

  const [showForm, setShowForm] = useState(false)
  // The connector whose tag lists are open for editing; one at a time.
  const [editing, setEditing] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [source, setSource] = useState('zapier')
  const [kinds, setKinds] = useState<Kind[]>(['note'])
  const [project, setProject] = useState('')
  const [newTags, setNewTags] = useState<Record<TagList, string[]>>({
    default_tag_ids: [],
    unplaced_tag_ids: [],
  })

  // Held in state only after a create or a rotate; never persisted.
  const [created, setCreated] = useState<ConnectorCreated | null>(null)
  const [copied, setCopied] = useState<string | null>(null)
  const endpoint = ingestEndpointUrl(window.location.origin)

  useEffect(() => {
    let active = true
    void (async () => {
      const h = workspaceHeader()
      try {
        const [list, tags, generics, conns, kinds] = await Promise.all([
          api.GET('/ingest-connectors', { params: { header: h } }),
          api.GET('/tags', { params: { header: h, query: { kind: 'project' } } }),
          api.GET('/tags', { params: { header: h, query: { kind: 'generic' } } }),
          api.GET('/mcp-connections', { params: { header: h } }),
          api.GET('/source-adapters', { params: { header: h } }),
        ])
        if (!active) return
        if (list.error) {
          setErr(errMessage(list.error))
        } else {
          setRows(list.data ?? [])
        }
        if (!tags.error) setProjects(tags.data ?? [])
        if (!generics.error) setGeneric(generics.data ?? [])
        if (!conns.error) setSources((conns.data ?? []).filter((x) => x.status === 'active'))
        if (!kinds.error) setAdapters(kinds.data ?? [])
      } catch (e) {
        // A request that never got an answer (network down, server gone)
        // rejects instead of returning an error body: say so, do not spin.
        if (active) setErr(thrownMessage(e))
      } finally {
        if (active) setLoading(false)
      }
    })()
    return () => {
      active = false
    }
  }, [tick])

  // A sync asked or running is followed until the server says it is done:
  // the list is re-read every SYNC_POLL_MS, at most SYNC_POLL_LIMIT times
  // per ask, and what it says replaces the local "asked" flag, so the row
  // never keeps saying "sync requested" after the worker ran.
  const [polls, setPolls] = useState(0)
  const waiting =
    Object.keys(asked).length > 0 ||
    rows.some((c) => c.mode === 'pull' && !c.revoked_at && (c.sync_requested_at || c.sync_running))
  useEffect(() => {
    if (!waiting || polls >= SYNC_POLL_LIMIT) return
    let active = true
    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          const list = await api.GET('/ingest-connectors', {
            params: { header: workspaceHeader() },
          })
          if (!active) return
          if (!list.error) {
            setRows(list.data ?? [])
            setAsked({})
          }
        } catch {
          // Unreachable for a moment: the next poll, or a reload, tells.
        }
        if (active) setPolls((n) => n + 1)
      })()
    }, SYNC_POLL_MS)
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [waiting, polls])

  function reload() {
    setErr(null)
    setTick((n) => n + 1)
  }

  function toggleKind(k: Kind) {
    setKinds((cur) => (cur.includes(k) ? cur.filter((x) => x !== k) : [...cur, k]))
  }

  /** The ids as the picker's chips; an id not in the catalogue shows as itself. */
  function chips(ids: string[]) {
    return ids.map((id) => generic.find((g) => g.id === id) ?? { id, name: id, kind: 'generic' })
  }

  async function onSetTags(c: Connector, list: TagList, ids: string[]) {
    await onPatch(c, { [list]: ids })
  }

  /** One edit of a connector's configuration, at the version the row shows. */
  async function onPatch(
    c: Connector,
    change: Omit<components['schemas']['IngestConnectorUpdateIn'], 'expected_version'>,
  ) {
    setErr(null)
    setPending(c.id)
    const res = await settle(
      api.PATCH('/ingest-connectors/{connector_id}', {
        params: { header: workspaceHeader(), path: { connector_id: c.id } },
        body: { expected_version: c.version, ...change },
      }),
    )
    setPending(null)
    if (!res) return
    if (res.error) {
      setErr(errMessage(res.error))
      return
    }
    reload()
  }

  function projectName(id: string | null | undefined): string {
    if (!id) return t('ingestConnectors.noProject')
    return projects.find((p) => p.id === id)?.name ?? id
  }

  async function onCreate(e: FormEvent) {
    e.preventDefault()
    setErr(null)
    if (mode === 'pull') {
      await onCreatePull()
      return
    }
    const body: components['schemas']['IngestConnectorCreateIn'] = {
      name,
      source,
      accepted_kinds: kinds,
      default_project_tag_id: project || null,
      default_tag_ids: newTags.default_tag_ids,
      unplaced_tag_ids: newTags.unplaced_tag_ids,
    }
    const res = await settle(
      api.POST('/ingest-connectors', { params: { header: workspaceHeader() }, body }),
    )
    if (!res) return
    const { data, error } = res
    if (error) {
      setErr(errMessage(error))
      return
    }
    setCreated(data ?? null)
    setShowForm(false)
    setName('')
    setKinds(['note'])
    setProject('')
    setNewTags({ default_tag_ids: [], unplaced_tag_ids: [] })
    reload()
  }

  async function onCreatePull() {
    const res = await settle(
      api.POST('/ingest-connectors/pull', {
        params: { header: workspaceHeader() },
        body: {
          name,
          adapter: adapter || adapters[0]?.name || '',
          mcp_connection_id: sourceId || sources[0]?.id || '',
          sync_interval: syncInterval,
          type_from_speakers: typeFromSpeakers,
          default_project_tag_id: project || null,
          default_tag_ids: newTags.default_tag_ids,
          unplaced_tag_ids: newTags.unplaced_tag_ids,
          takes_over_connector_id: replaces || null,
        },
      }),
    )
    if (!res) return
    if (res.error) {
      setErr(errMessage(res.error))
      return
    }
    setShowForm(false)
    setName('')
    setProject('')
    setReplaces('')
    setNewTags({ default_tag_ids: [], unplaced_tag_ids: [] })
    reload()
  }

  async function onSync(id: string) {
    setErr(null)
    const res = await settle(
      api.POST('/ingest-connectors/{connector_id}/sync', {
        params: { header: workspaceHeader(), path: { connector_id: id } },
      }),
    )
    if (!res) return
    if (res.error) {
      setErr(errMessage(res.error))
      return
    }
    const state = res.data?.state
    if (state) setAsked((cur) => ({ ...cur, [id]: state }))
    setPolls(0)
  }

  /** The pull connector's state, in one line: running, asked, or the last sync. */
  function syncLine(c: Connector): string {
    if (c.sync_running || asked[c.id] === 'running') return t('ingestConnectors.pull.syncing')
    if (asked[c.id] === 'queued' || c.sync_requested_at) return t('ingestConnectors.pull.queued')
    if (!c.last_sync_at || !c.last_sync_outcome) return t('ingestConnectors.pull.neverSynced')
    const counts = c.last_sync_counts ?? {}
    return [
      t('ingestConnectors.pull.lastSync', {
        when: new Date(c.last_sync_at).toLocaleString(),
        outcome: t(`ingestConnectors.pull.outcome.${c.last_sync_outcome}`),
      }),
      t('ingestConnectors.pull.counts', {
        created: counts.created ?? 0,
        updated: counts.updated ?? 0,
        unchanged: counts.unchanged ?? 0,
        failed: counts.failed ?? 0,
      }),
    ].join(' · ')
  }

  /** Where a takeover stands: counted by the server on every read, so it
   *  does not vanish when the next run's counters replace the first's. */
  function takeoverLine(c: Connector): string | null {
    if (!c.takeover) return null
    return [
      t('ingestConnectors.pull.adopted', { adopted: c.takeover.adopted }),
      ...(c.takeover.not_adopted
        ? [t('ingestConnectors.pull.notAdopted', { count: c.takeover.not_adopted })]
        : []),
    ].join(' · ')
  }

  // What a pull connector can take over: a live push connector that delivers notes.
  const replaceable = rows.filter(
    (c) => c.mode === 'push' && !c.revoked_at && c.accepted_kinds.includes('note'),
  )
  /** The push connector a pull one replaces, while it still receives deliveries. */
  function liveReplaced(c: Connector): Connector | undefined {
    if (!c.takes_over_connector_id) return undefined
    return rows.find((r) => r.id === c.takes_over_connector_id && !r.revoked_at)
  }

  async function onRotate(id: string) {
    if (!window.confirm(t('ingestConnectors.rotateConfirm'))) return
    setErr(null)
    const res = await settle(
      api.POST('/ingest-connectors/{connector_id}/rotate', {
        params: { header: workspaceHeader(), path: { connector_id: id } },
      }),
    )
    if (!res) return
    const { data, error } = res
    if (error) {
      setErr(errMessage(error))
      return
    }
    setCreated(data ?? null)
    reload()
  }

  async function onRevoke(id: string) {
    if (!window.confirm(t('ingestConnectors.revokeConfirm'))) return
    setErr(null)
    const res = await settle(
      api.POST('/ingest-connectors/{connector_id}/revoke', {
        params: { header: workspaceHeader(), path: { connector_id: id } },
      }),
    )
    if (!res) return
    const { error } = res
    if (error) {
      setErr(errMessage(error))
      return
    }
    reload()
  }

  async function onDelete(c: Connector) {
    // A pull connector that replaces this one stops binding its deliveries:
    // say how many are still unbound before they become unbindable.
    const heir = rows.find((r) => r.takes_over_connector_id === c.id && !r.revoked_at)
    const unbound = heir?.takeover?.not_adopted ?? 0
    const question = unbound
      ? t('ingestConnectors.deleteEndsTakeover', { pull: heir?.name, count: unbound })
      : t('ingestConnectors.deleteConfirm')
    if (!window.confirm(question)) return
    setErr(null)
    const res = await settle(
      api.DELETE('/ingest-connectors/{connector_id}', {
        params: { header: workspaceHeader(), path: { connector_id: c.id } },
      }),
    )
    if (!res) return
    if (res.error) {
      setErr(errMessage(res.error))
      return
    }
    reload()
  }

  /** Awaits a request; one that never got an answer is shown, not thrown. */
  async function settle<T>(p: Promise<T>): Promise<T | null> {
    try {
      return await p
    } catch (e) {
      setErr(thrownMessage(e))
      return null
    }
  }

  async function copy(label: string, text: string) {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(label)
      window.setTimeout(() => setCopied(null), 2000)
    } catch {
      // No clipboard: the value is on the screen to be copied by hand.
    }
  }

  return (
    <section className="card card--wide">
      <h2>{t('ingestConnectors.title')}</h2>
      <p>{t('ingestConnectors.intro')}</p>
      <div className="row aiconnector__row">
        <code className="aiconnector__url" aria-label={t('ingestConnectors.endpointLabel')}>
          {endpoint}
        </code>
        <button
          type="button"
          className="btn--ghost btn--sm"
          onClick={() => void copy('endpoint', endpoint)}
        >
          {copied === 'endpoint' ? t('aiAssistants.copied') : t('aiAssistants.copy')}
        </button>
      </div>
      <p className="hint">{t('ingestConnectors.howTo')}</p>
      {err && <p className="err">{err}</p>}
      {loading && <p>{t('home.loading')}</p>}

      {created && (
        <div className="field">
          <p className="err">{t('ingestConnectors.secretWarning')}</p>
          <textarea
            readOnly
            aria-label={t('ingestConnectors.keyLabel')}
            value={created.raw}
            rows={2}
            onFocus={(e) => e.currentTarget.select()}
            className="ingest__key"
          />
          <div className="row">
            <button type="button" className="btn--sm" onClick={() => void copy('key', created.raw)}>
              {copied === 'key' ? t('aiAssistants.copied') : t('ingestConnectors.copyKey')}
            </button>
            <button type="button" className="btn--sm btn--ghost" onClick={() => setCreated(null)}>
              {t('ingestConnectors.dismiss')}
            </button>
          </div>
        </div>
      )}

      {!loading && rows.length === 0 && !created && (
        <p className="muted">{t('ingestConnectors.empty')}</p>
      )}

      {rows.length > 0 && (
        // Its own list, not `.list`: a connector is a small panel with
        // settings under its header, and `.list li` styles every nested
        // <li> as a bordered row and pushes every nested button right, which
        // turned each tag of the pickers below into a 47px box.
        <ul className="ingest__list">
          {rows.map((c) => (
            <li key={c.id} className={c.revoked_at ? 'ingest__item ingest__item--revoked' : 'ingest__item'}>
              <div className="ingest__head">
                <strong>{c.name}</strong>
                <span className="muted">{c.source}</span>
                {c.prefix && <code className="ingest__prefix">{c.prefix}</code>}
                {c.revoked_at ? (
                  <span className="ingest__actions">
                    <em>{t('ingestConnectors.revoked')}</em>
                    <button
                      type="button"
                      className="btn--sm btn--danger"
                      onClick={() => void onDelete(c)}
                    >
                      {t('ingestConnectors.delete')}
                    </button>
                  </span>
                ) : (
                  <span className="ingest__actions">
                    <button
                      type="button"
                      className="btn--sm btn--ghost"
                      aria-expanded={editing === c.id}
                      onClick={() => setEditing(editing === c.id ? null : c.id)}
                    >
                      {editing === c.id
                        ? t('ingestConnectors.doneTags')
                        : c.mode === 'pull'
                          ? t('ingestConnectors.edit')
                          : t('ingestConnectors.editTags')}
                    </button>
                    {c.mode === 'pull' ? (
                      <button type="button" className="btn--sm" onClick={() => void onSync(c.id)}>
                        {t('ingestConnectors.pull.syncNow')}
                      </button>
                    ) : (
                      <button type="button" className="btn--sm" onClick={() => void onRotate(c.id)}>
                        {t('ingestConnectors.rotate')}
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn--sm btn--danger"
                      onClick={() => void onRevoke(c.id)}
                    >
                      {t('ingestConnectors.revoke')}
                    </button>
                  </span>
                )}
              </div>
              <p className="ingest__meta muted">
                {c.accepted_kinds.map((k) => t(`ingestConnectors.kind.${k}`)).join(', ')} →{' '}
                {projectName(c.default_project_tag_id)}
                {c.expires_at && (
                  <>
                    {' · '}
                    {t('ingestConnectors.expiresAt')}: {new Date(c.expires_at).toLocaleDateString()}
                  </>
                )}
                {c.last_used_at && (
                  <>
                    {' · '}
                    {t('ingestConnectors.lastUsedAt')}: {new Date(c.last_used_at).toLocaleString()}
                  </>
                )}
              </p>
              {c.mode === 'pull' && !c.revoked_at && (
                <p className="ingest__meta muted">
                  {syncLine(c)}
                  {c.next_sync_at && (
                    <>
                      {' · '}
                      {t('ingestConnectors.pull.nextSync', {
                        when: new Date(c.next_sync_at).toLocaleString(),
                      })}
                    </>
                  )}
                </p>
              )}
              {c.mode === 'pull' && !c.revoked_at && takeoverLine(c) && (
                <p className="ingest__meta muted">{takeoverLine(c)}</p>
              )}
              {c.mode === 'pull' && !c.revoked_at && (c.takeover?.leftovers?.length ?? 0) > 0 && (
                // Which deliveries no recording took: the count alone left the
                // person to search the worker log for them.
                <div className="ingest__leftovers">
                  <p className="hint">{t('ingestConnectors.pull.leftovers')}</p>
                  <ul>
                    {c.takeover?.leftovers?.map((x) => (
                      <li key={x.note_id}>
                        <Link to={`/notes/${x.note_id}`}>{x.title || x.external_ref}</Link>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {c.mode === 'pull' && c.last_sync_error && !c.revoked_at && (
                <p className="hint">{c.last_sync_error}</p>
              )}
              {c.mode === 'pull' && !c.revoked_at && liveReplaced(c) && (
                <p className="hint">
                  {t('ingestConnectors.pull.revokeReplaced', { name: liveReplaced(c)?.name })}
                </p>
              )}
              {!c.revoked_at && (
                <>
                  <div className="ingest__tags">
                    {TAG_LISTS.map((list) =>
                      editing === c.id ? (
                        <div key={list} className="field">
                          <span>{t(`ingestConnectors.tags.${list}`)}</span>
                          <TagPicker
                            selected={chips(c[list])}
                            all={generic}
                            disabled={pending === c.id}
                            onAdd={(id) => void onSetTags(c, list, [...c[list], id])}
                            onRemove={(id) =>
                              void onSetTags(
                                c,
                                list,
                                c[list].filter((x) => x !== id),
                              )
                            }
                          />
                        </div>
                      ) : (
                        // Read-only until "Edit tags": the pickers' browsable
                        // list is what made every row tall, and the tags are
                        // set once and read many times.
                        <div key={list} className="ingest__taglist">
                          <span className="muted">{t(`ingestConnectors.tags.${list}`)}:</span>
                          {c[list].length === 0 ? (
                            <span className="hint">{t('tagpicker.none')}</span>
                          ) : (
                            chips(c[list]).map((g) => (
                              <span key={g.id} className="chip">
                                {g.name}
                              </span>
                            ))
                          )}
                        </div>
                      ),
                    )}
                  </div>
                  {c.mode === 'pull' && editing !== c.id && (
                    // Read-only until "Edit", like the tags: a setting that is
                    // only drawn while editing is one nobody knows exists.
                    <div className="ingest__tags">
                      <div className="ingest__taglist">
                        <span className="muted">{t('ingestConnectors.pull.interval')}:</span>
                        <span>{t(`ingestConnectors.pull.intervals.${c.sync_interval ?? 'manual'}`)}</span>
                      </div>
                      <div className="ingest__taglist">
                        <span className="muted">{t('ingestConnectors.pull.categorisation')}:</span>
                        <span>
                          {(c.type_from_speakers ?? true)
                            ? t('ingestConnectors.pull.on')
                            : t('ingestConnectors.pull.off')}
                        </span>
                      </div>
                    </div>
                  )}
                  {c.mode === 'pull' && editing === c.id && (
                    <div className="ingest__tags">
                      <label className="field">
                        <span>{t('ingestConnectors.pull.interval')}</span>
                        <select
                          value={c.sync_interval ?? 'manual'}
                          disabled={pending === c.id}
                          onChange={(e) => void onPatch(c, { sync_interval: e.target.value as Interval })}
                        >
                          {INTERVALS.map((i) => (
                            <option key={i} value={i}>
                              {t(`ingestConnectors.pull.intervals.${i}`)}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label className="row">
                        <input
                          type="checkbox"
                          checked={c.type_from_speakers ?? true}
                          disabled={pending === c.id}
                          onChange={(e) => void onPatch(c, { type_from_speakers: e.target.checked })}
                        />
                        {t('ingestConnectors.pull.typeFromSpeakers')}
                      </label>
                    </div>
                  )}
                  {(c.mode === 'pull' || c.accepted_kinds.includes('note')) && (
                    // Routing by content (docs/adr/0107): off until switched
                    // on, and only into the projects listed here.
                    <div className="ingest__tags">
                      {editing === c.id ? (
                        <>
                          <label className="row">
                            <input
                              type="checkbox"
                              checked={c.routing_enabled ?? false}
                              disabled={pending === c.id}
                              onChange={(e) => void onPatch(c, { routing_enabled: e.target.checked })}
                            />
                            {t('ingestConnectors.routing.enable')}
                          </label>
                          <p className="hint">{t('ingestConnectors.routing.hint')}</p>
                          <fieldset className="field">
                            <legend>{t('ingestConnectors.routing.allowed')}</legend>
                            {projects.map((p) => {
                              const ids = c.route_project_ids ?? []
                              return (
                                <label key={p.id} className="row">
                                  <input
                                    type="checkbox"
                                    checked={ids.includes(p.id)}
                                    disabled={pending === c.id}
                                    onChange={(e) =>
                                      void onPatch(c, {
                                        route_project_ids: e.target.checked
                                          ? [...ids, p.id]
                                          : ids.filter((x) => x !== p.id),
                                      })
                                    }
                                  />
                                  {p.name}
                                </label>
                              )
                            })}
                          </fieldset>
                        </>
                      ) : (
                        <div className="ingest__taglist">
                          <span className="muted">{t('ingestConnectors.routing.label')}:</span>
                          {!(c.routing_enabled ?? false) ? (
                            <span>{t('ingestConnectors.pull.off')}</span>
                          ) : (c.route_project_ids ?? []).length === 0 ? (
                            <span className="hint">{t('ingestConnectors.routing.none')}</span>
                          ) : (
                            (c.route_project_ids ?? []).map((id) => (
                              <span key={id} className="chip">
                                {projectName(id)}
                              </span>
                            ))
                          )}
                        </div>
                      )}
                    </div>
                  )}
                  {c.mode !== 'pull' && <IngestOAuthGrants connectorId={c.id} />}
                </>
              )}
            </li>
          ))}
        </ul>
      )}

      {!showForm && (
        <button type="button" className="btn--sm" onClick={() => setShowForm(true)}>
          {t('ingestConnectors.create')}
        </button>
      )}

      {showForm && (
        <form onSubmit={(e) => void onCreate(e)}>
          <fieldset className="field">
            <legend>{t('ingestConnectors.pull.modeLabel')}</legend>
            {(['push', 'pull'] as Mode[]).map((m) => (
              <label key={m} className="row">
                <input
                  type="radio"
                  name="ingest-mode"
                  checked={mode === m}
                  onChange={() => setMode(m)}
                />
                {t(m === 'push' ? 'ingestConnectors.pull.modePush' : 'ingestConnectors.pull.modePull')}
              </label>
            ))}
          </fieldset>
          <label>
            {t('ingestConnectors.name')}
            <input required maxLength={120} value={name} onChange={(e) => setName(e.target.value)} />
          </label>
          {mode === 'pull' ? (
            <>
              <p className="hint">{t('ingestConnectors.pull.pullHint')}</p>
              {sources.length === 0 ? (
                <p className="err">{t('ingestConnectors.pull.noConnection')}</p>
              ) : (
                <label>
                  {t('ingestConnectors.pull.connection')}
                  <select value={sourceId} onChange={(e) => setSourceId(e.target.value)}>
                    {sources.map((x) => (
                      <option key={x.id} value={x.id}>
                        {x.name}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              <label>
                {t('ingestConnectors.pull.adapter')}
                <select value={adapter} onChange={(e) => setAdapter(e.target.value)}>
                  {adapters.map((a) => (
                    <option key={a.name} value={a.name}>
                      {a.label}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                {t('ingestConnectors.pull.interval')}
                <select
                  value={syncInterval}
                  onChange={(e) => setSyncInterval(e.target.value as Interval)}
                >
                  {INTERVALS.map((i) => (
                    <option key={i} value={i}>
                      {t(`ingestConnectors.pull.intervals.${i}`)}
                    </option>
                  ))}
                </select>
              </label>
              <label className="row">
                <input
                  type="checkbox"
                  checked={typeFromSpeakers}
                  onChange={(e) => setTypeFromSpeakers(e.target.checked)}
                />
                {t('ingestConnectors.pull.typeFromSpeakers')}
              </label>
              {replaceable.length > 0 && (
                <label>
                  {t('ingestConnectors.pull.replaces')}
                  <select value={replaces} onChange={(e) => setReplaces(e.target.value)}>
                    <option value="">{t('ingestConnectors.pull.replacesNone')}</option>
                    {replaceable.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.name} ({c.source})
                      </option>
                    ))}
                  </select>
                  <span className="hint">{t('ingestConnectors.pull.replacesHint')}</span>
                </label>
              )}
            </>
          ) : (
            <>
          <label>
            {t('ingestConnectors.source')}
            <input
              required
              maxLength={64}
              value={source}
              onChange={(e) => setSource(e.target.value)}
            />
          </label>
          <fieldset className="field">
            <legend>{t('ingestConnectors.kinds')}</legend>
            {KINDS.map((k) => (
              <label key={k} className="row">
                <input type="checkbox" checked={kinds.includes(k)} onChange={() => toggleKind(k)} />
                {t(`ingestConnectors.kind.${k}`)}
              </label>
            ))}
          </fieldset>
            </>
          )}
          <label>
            {t('ingestConnectors.defaultProject')}
            <select value={project} onChange={(e) => setProject(e.target.value)}>
              <option value="">{t('ingestConnectors.noProject')}</option>
              {projects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
          <p className="hint">{t('ingestConnectors.defaultProjectHint')}</p>
          {TAG_LISTS.map((list) => (
            <div key={list} className="field">
              <span>{t(`ingestConnectors.tags.${list}`)}</span>
              <TagPicker
                selected={chips(newTags[list])}
                all={generic}
                onAdd={(id) => setNewTags((cur) => ({ ...cur, [list]: [...cur[list], id] }))}
                onRemove={(id) =>
                  setNewTags((cur) => ({ ...cur, [list]: cur[list].filter((x) => x !== id) }))
                }
              />
            </div>
          ))}
          <p className="hint">{t('ingestConnectors.tags.hint')}</p>
          <button
            type="submit"
            className="btn--sm"
            disabled={
              mode === 'pull' ? sources.length === 0 || adapters.length === 0 : kinds.length === 0
            }
          >
            {t('ingestConnectors.confirmCreate')}
          </button>{' '}
          <button type="button" className="btn--sm btn--ghost" onClick={() => setShowForm(false)}>
            {t('ingestConnectors.cancel')}
          </button>
        </form>
      )}
    </section>
  )
}
