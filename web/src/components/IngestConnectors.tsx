import { useEffect, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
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

type Connector = components['schemas']['IngestConnectorOut']
type ConnectorCreated = components['schemas']['IngestConnectorCreateOut']
type Kind = components['schemas']['IngestKind']
type Tag = components['schemas']['TagOut']

const KINDS: Kind[] = ['note', 'task']

// A connector's two tag lists (docs/adr/0092): generic tags only, applied
// when an item is created and never after.
type TagList = 'default_tag_ids' | 'unplaced_tag_ids'
const TAG_LISTS: TagList[] = ['default_tag_ids', 'unplaced_tag_ids']

function thrownMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

export function IngestConnectors() {
  const { t } = useTranslation()
  const [rows, setRows] = useState<Connector[]>([])
  const [projects, setProjects] = useState<Tag[]>([])
  const [generic, setGeneric] = useState<Tag[]>([])
  const [pending, setPending] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [tick, setTick] = useState(0)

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
        const [list, tags, generics] = await Promise.all([
          api.GET('/ingest-connectors', { params: { header: h } }),
          api.GET('/tags', { params: { header: h, query: { kind: 'project' } } }),
          api.GET('/tags', { params: { header: h, query: { kind: 'generic' } } }),
        ])
        if (!active) return
        if (list.error) {
          setErr(errMessage(list.error))
        } else {
          setRows(list.data ?? [])
        }
        if (!tags.error) setProjects(tags.data ?? [])
        if (!generics.error) setGeneric(generics.data ?? [])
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
    setErr(null)
    setPending(c.id)
    const res = await settle(
      api.PATCH('/ingest-connectors/{connector_id}', {
        params: { header: workspaceHeader(), path: { connector_id: c.id } },
        body: { expected_version: c.version, [list]: ids },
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
                <code className="ingest__prefix">{c.prefix}</code>
                {c.revoked_at ? (
                  <em className="ingest__actions">{t('ingestConnectors.revoked')}</em>
                ) : (
                  <span className="ingest__actions">
                    <button
                      type="button"
                      className="btn--sm btn--ghost"
                      aria-expanded={editing === c.id}
                      onClick={() => setEditing(editing === c.id ? null : c.id)}
                    >
                      {editing === c.id ? t('ingestConnectors.doneTags') : t('ingestConnectors.editTags')}
                    </button>
                    <button type="button" className="btn--sm" onClick={() => void onRotate(c.id)}>
                      {t('ingestConnectors.rotate')}
                    </button>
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
                {' · '}
                {t('ingestConnectors.expiresAt')}: {new Date(c.expires_at).toLocaleDateString()}
                {c.last_used_at && (
                  <>
                    {' · '}
                    {t('ingestConnectors.lastUsedAt')}: {new Date(c.last_used_at).toLocaleString()}
                  </>
                )}
              </p>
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
                  <IngestOAuthGrants connectorId={c.id} />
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
          <label>
            {t('ingestConnectors.name')}
            <input required maxLength={120} value={name} onChange={(e) => setName(e.target.value)} />
          </label>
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
          <button type="submit" className="btn--sm" disabled={kinds.length === 0}>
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
