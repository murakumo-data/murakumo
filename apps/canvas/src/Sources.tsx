import { useEffect, useMemo, useState } from 'react'

import { BackBar } from './BackBar'

import { api, ApiError, type BrowseSchema, type Connection, type ImportReport, type SourceInfo, type SourceUsage, type State } from './api'
import { UploadButton } from './Build'
import { ConnectionEditor } from './Connection'
import { SignIn } from './SignIn'
import { LoadDialog } from './LoadData'
import { sampleable } from './sample'
import { SourceTablePicker } from './SourceTables'

type Run = (action: () => Promise<State>) => Promise<boolean>

// Sources: what each one is and where it is read from; add one; browse a database's tables and
// import the ones you tick, after seeing what the import would change.

const KINDS: { value: string; label: string; placeholder: string; help: string }[] = [
  {
    value: 'connect',
    label: 'Fetch its data: Dynamics 365, an API, a database, files…',
    placeholder: '',
    help: 'Next you choose what it is: Microsoft Dynamics 365, another API, a database or files. Its tables are made from what comes back.',
  },
  { value: 'snowflake', label: 'Snowflake', placeholder: '', help: 'Next you sign in: account, user and password (or key pair, or SSO).' },
  { value: 'postgres', label: 'PostgreSQL', placeholder: '', help: 'Next you sign in: host, database, user and password.' },
  { value: 'redshift', label: 'Amazon Redshift', placeholder: '', help: 'Next you sign in: the cluster or workgroup endpoint, user and password.' },
  { value: 'bigquery', label: 'Google BigQuery', placeholder: '', help: 'Next you sign in: the project, with gcloud or a service account key.' },
  { value: 'databricks', label: 'Databricks', placeholder: '', help: 'Next you sign in: a SQL warehouse’s hostname and HTTP path, and a token.' },
  {
    value: 'database',
    label: 'Another database, by a connection string (DuckDB…)',
    placeholder: 'CRM_DB_URL',
    help: 'The name of an environment variable that holds the connection string. The string itself never goes into murakumo.yaml.',
  },
  { value: 'csv', label: 'Data dictionary (CSV)', placeholder: 'dictionaries/erp.csv', help: 'One row per column.' },
  { value: 'excel', label: 'Data dictionary (Excel)', placeholder: 'dictionaries/erp.xlsx', help: 'One row per column.' },
  {
    value: 'file',
    label: 'Data file (Parquet, CSV, JSON)',
    placeholder: 'data/trips.parquet or https://…',
    help: 'Its columns and types become a table.',
  },
  { value: 'openapi', label: 'API (OpenAPI spec)', placeholder: 'specs/api.yaml or https://…', help: 'One table per object schema.' },
  {
    value: 'protobuf',
    label: 'Protobuf (.proto)',
    placeholder: 'protos/ or protos/orders.proto',
    help: 'One table per message type, in a .proto file or a folder of them; an envelope’s oneof becomes a table per choice. Then add a Kafka or files connection to fetch them.',
  },
]

const SIGNIN = ['snowflake', 'postgres', 'redshift', 'bigquery', 'databricks']
const browsable = (s: SourceInfo) => s.kind === 'database' || SIGNIN.includes(s.kind ?? '')

type View =
  | { kind: 'list' }
  | { kind: 'browse'; source: SourceInfo }
  | { kind: 'reimport'; source: SourceInfo }
  | { kind: 'connect'; name: string }
  | { kind: 'signin'; name: string; as?: string }
  | { kind: 'tables'; name: string }

export function SourcesPanel({
  state,
  run,
  onMessage,
  startJob,
}: {
  state: State
  run: Run
  onMessage: (text: string) => void
  startJob: (kind: string, options?: Record<string, unknown>, here?: boolean) => Promise<unknown>
}) {
  const [view, setView] = useState<View>({ kind: 'list' })
  const [adding, setAdding] = useState(false)
  const [removing, setRemoving] = useState<string | null>(null)
  const [loading, setLoading] = useState<string | null>(null) // a source to fetch and load, asking how many rows
  // How each source's data is fetched (its connection, in murakumo.yaml), read with the stack.
  const [connections, setConnections] = useState<Record<string, Connection | null>>({})
  const [fetched, setFetched] = useState<string[]>([]) // with a connection, or signed in to Snowflake
  useEffect(() => {
    api.stack().then(
      (info) => {
        setConnections(Object.fromEntries(info.sources.map((s) => [s.name, s.connection])))
        setFetched(info.connected)
      },
      () => {},
    )
  }, [state.revision, view.kind])

  if (view.kind === 'connect') {
    const tables = (state.model?.entities ?? []).filter((e) => e.layer === 'raw' && e.source === view.name).map((e) => e.name)
    return (
      <ConnectionEditor
        key={view.name}
        source={view.name}
        initial={connections[view.name] ?? null}
        tables={tables}
        run={run}
        startJob={startJob}
        onBack={() => setView({ kind: 'list' })}
        onMessage={onMessage}
      />
    )
  }

  if (view.kind === 'signin') {
    return (
      <SignIn
        key={`${view.name}-${view.as ?? ''}`}
        source={view.name}
        kind={view.as}
        run={run}
        onBack={() => setView({ kind: 'list' })}
        onSignedIn={async () => {
          const fresh = (await api.state()).sources.find((s) => s.name === view.name)
          setView(fresh ? { kind: 'browse', source: fresh } : { kind: 'list' })
        }}
      />
    )
  }

  if (view.kind === 'tables') {
    return (
      <div className="sources">
        <BackBar onBack={() => setView({ kind: 'list' })} title={view.name} />
        <h3 className="section__title">Choose {view.name}’s tables</h3>
        <SourceTablePicker
          source={view.name}
          run={run}
          onAdded={(table) => onMessage(`${table} is on the canvas. Next: Fetch and load ${view.name}.`)}
        />
      </div>
    )
  }

  if (view.kind === 'browse') {
    return <Browser source={view.source} run={run} onBack={() => setView({ kind: 'list' })} onMessage={onMessage} />
  }
  if (view.kind === 'reimport') {
    return (
      <div className="sources">
        <BackBar onBack={() => setView({ kind: 'list' })} title={view.source.name} />
        <h3 className="section__title">Re-import {view.source.name}</h3>
        <p className="muted small">
          Reads <code>{view.source.from}</code> again and shows what would change in the model.
        </p>
        <ImportPreview
          source={view.source}
          tables={null}
          run={run}
          onDone={(text) => {
            onMessage(text)
            setView({ kind: 'list' })
          }}
        />
      </div>
    )
  }

  return (
    <div className="sources">
      <p className="muted small">
        Where raw tables come from. Sources are declared in <code>murakumo.yaml</code>; importing one reads only its
        structure (tables, columns, keys), never its rows.
      </p>
      {state.sources.length === 0 && <p className="muted">No sources yet.</p>}
      <ul className="sources__list">
        {state.sources.map((s) => (
          <li key={s.name} className="sources__item">
            <div className="sources__head">
              <strong>{s.name}</strong>
              {s.kind && <span className="badge badge--neutral">{s.kind}</span>}
              <span className="muted small">
                {s.tables} {s.tables === 1 ? 'table' : 'tables'}
              </span>
              {state.editable && (
                <button
                  className="icon-button sources__remove"
                  aria-label={`Remove ${s.name}`}
                  title={`Remove ${s.name}…`}
                  onClick={() => setRemoving(removing === s.name ? null : s.name)}
                >
                  ×
                </button>
              )}
            </div>
            {removing === s.name && (
              <RemoveSource
                name={s.name}
                run={run}
                onDone={(text) => {
                  setRemoving(null)
                  if (text) onMessage(text)
                }}
              />
            )}
            {s.from ? (
              <code className="sources__from">{s.from}</code>
            ) : connections[s.name] ? null : (
              <span className="muted small">No from: line, so it is edited by hand or with the CLI.</span>
            )}
            {s.updated && (
              <span className="muted small">Updated {new Date(s.updated).toLocaleString()}</span>
            )}
            {connections[s.name] ? (
              <span className="small">
                Fetched by Murakumo: <span className="badge badge--neutral">{connections[s.name]!.kind}</span>
              </span>
            ) : fetched.includes(s.name) ? (
              <span className="small">
                Fetched by Murakumo with its sign-in: <span className="badge badge--neutral">{s.kind}</span>
              </span>
            ) : null}
            {state.editable && (
              <div className="sources__actions">
                <button className="button button--small" onClick={() => setView({ kind: 'connect', name: s.name })}>
                  {connections[s.name] ? 'Connection' : 'Connect…'}
                </button>
                {(connections[s.name] || fetched.includes(s.name)) && (
                  <button
                    className="button button--small"
                    title={`Fetch from ${s.name} only, then load it into its raw tables`}
                    onClick={() =>
                      sampleable(connections[s.name]?.kind ?? s.kind) ? setLoading(s.name) : startJob('ingest', { source: s.name, load: true })
                    }
                  >
                    Fetch and load
                  </button>
                )}
                {fetched.includes(s.name) && (connections[s.name]?.kind ?? s.kind) === 'snowflake' && (
                  <button
                    className="button button--small"
                    title="Every table in the database with its row count; each column's type and how full it is, from its first 1,000 rows"
                    onClick={() => setView({ kind: 'tables', name: s.name })}
                  >
                    Choose tables…
                  </button>
                )}
                {SIGNIN.includes(s.kind ?? '') && (
                  <button className="button button--small" onClick={() => setView({ kind: 'signin', name: s.name })}>
                    Sign-in
                  </button>
                )}
                {s.from &&
                  (browsable(s) ? (
                    <button className="button button--small" onClick={() => setView({ kind: 'browse', source: s })}>
                      Browse tables
                    </button>
                  ) : (
                    <button className="button button--small" onClick={() => setView({ kind: 'reimport', source: s })}>
                      Re-import
                    </button>
                  ))}
              </div>
            )}
          </li>
        ))}
      </ul>
      {loading && (
        <LoadDialog state={state} connected={fetched} only={loading} startJob={startJob} onClose={() => setLoading(null)} />
      )}
      {state.editable &&
        (adding ? (
          <AddSource
            run={run}
            onDone={() => setAdding(false)}
            onConnect={(name) => {
              setAdding(false)
              setView({ kind: 'connect', name })
            }}
            onSignIn={(name, as) => {
              setAdding(false)
              setView({ kind: 'signin', name, as })
            }}
          />
        ) : (
          <button className="button button--small" onClick={() => setAdding(true)}>
            + Add source
          </button>
        ))}
    </div>
  )
}

/** What removing a source takes with it, shown before anything is removed. */
function RemoveSource({ name, run, onDone }: { name: string; run: Run; onDone: (text?: string) => void }) {
  const [usage, setUsage] = useState<SourceUsage | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [secrets, setSecrets] = useState(true)
  useEffect(() => {
    api.sourceUsage(name).then(setUsage, (e) => setError(e instanceof ApiError ? e.message : String(e)))
  }, [name])
  if (error) return <p className="stack__problem stack__problem--error">{error}</p>
  if (!usage) return <p className="muted small">Looking at what it holds…</p>
  const blocked = usage.used_by.length > 0
  return (
    <div className="sources__confirm" role="alertdialog" aria-label={`Remove ${name}`}>
      <p className="small">
        <strong>Remove {name}?</strong>{' '}
        {usage.tables.length > 0
          ? `Its ${usage.tables.length} ${usage.tables.length === 1 ? 'table' : 'tables'}${
              usage.relationships ? ` and ${usage.relationships} ${usage.relationships === 1 ? 'relationship' : 'relationships'}` : ''
            } go from the model too.`
          : 'It has no tables on the canvas.'}{' '}
        Undo brings it all back.
      </p>
      {usage.tables.length > 0 && (
        <p className="muted small">
          {usage.tables.slice(0, 8).join(', ')}
          {usage.tables.length > 8 ? ` and ${usage.tables.length - 8} more` : ''}
        </p>
      )}
      {blocked && (
        <p className="stack__problem stack__problem--error">
          Made from its tables: {usage.used_by.slice(0, 6).join(', ')}
          {usage.used_by.length > 6 ? '…' : ''}. Change those first.
        </p>
      )}
      {usage.secrets.length > 0 && (
        <label className="row small">
          <input type="checkbox" checked={secrets} onChange={(e) => setSecrets(e.target.checked)} /> Also forget its sign-in in .env (
          {usage.secrets.join(', ')}); undo does not bring that back
        </label>
      )}
      <div className="dialog__actions">
        <button className="button button--small" onClick={() => onDone()}>
          Cancel
        </button>
        <button
          className="button button--small button--danger"
          disabled={blocked}
          onClick={async () => {
            if (await run(() => api.removeSource(name, true, secrets && usage.secrets.length > 0))) {
              onDone(`Removed ${name}${usage.tables.length ? ` and its ${usage.tables.length} tables` : ''}.`)
            }
          }}
        >
          Remove {name}
        </button>
      </div>
    </div>
  )
}

function AddSource({
  run,
  onDone,
  onConnect,
  onSignIn,
}: {
  run: Run
  onDone: () => void
  onConnect: (name: string) => void
  onSignIn: (name: string, kind: string) => void
}) {
  const [draft, setDraft] = useState({ name: '', kind: 'connect', location: '' })
  const kind = KINDS.find((k) => k.value === draft.kind)!
  return (
    <form
      className="sources__add"
      onSubmit={async (e) => {
        e.preventDefault()
        const name = draft.name.trim().toLowerCase().replace(/[^a-z0-9_]+/g, '_')
        if (draft.kind === 'connect') return onConnect(name)
        if (SIGNIN.includes(draft.kind)) return onSignIn(name, draft.kind)
        if (await run(() => api.addSource({ ...draft, name: draft.name.trim(), location: draft.location.trim() }))) onDone()
      }}
    >
      <h3 className="section__title">New source</h3>
      <label className="row">
        <span className="row__label">Name</span>
        <input
          className="input"
          autoFocus
          placeholder="crm"
          value={draft.name}
          onChange={(e) => setDraft({ ...draft, name: e.target.value })}
        />
      </label>
      <label className="row">
        <span className="row__label">Kind</span>
        <select className="input" value={draft.kind} onChange={(e) => setDraft({ ...draft, kind: e.target.value })}>
          {KINDS.map((k) => (
            <option key={k.value} value={k.value}>
              {k.label}
            </option>
          ))}
        </select>
      </label>
      {draft.kind !== 'connect' && !SIGNIN.includes(draft.kind) && (
        <label className="row">
          <span className="row__label">{draft.kind === 'database' ? 'Variable' : 'Path or URL'}</span>
          <input
            className="input"
            placeholder={kind.placeholder}
            value={draft.location}
            onChange={(e) => setDraft({ ...draft, location: e.target.value })}
          />
        </label>
      )}
      <p className="muted small">{kind.help}</p>
      {['csv', 'excel', 'file'].includes(draft.kind) && (
        <div className="sources__upload">
          <UploadButton
            label="Choose a file from this computer…"
            accept={draft.kind === 'excel' ? '.xlsx,.xls' : draft.kind === 'csv' ? '.csv,.tsv' : '.csv,.tsv,.parquet,.json,.jsonl,.xlsx'}
            onAdded={(upload) =>
              setDraft({
                ...draft,
                location: upload.path,
                name: draft.name || upload.name.replace(/\.[^.]+$/, '').toLowerCase().replace(/[^a-z0-9_]+/g, '_'),
              })
            }
          />
          <span className="muted small">It is copied into data/ (ignored by git) and read from there.</span>
        </div>
      )}
      <div className="dialog__actions">
        <button type="button" className="button button--small" onClick={onDone}>
          Cancel
        </button>
        <button type="submit" className="button button--small button--primary" disabled={!draft.name.trim()}>
          {draft.kind === 'connect' ? 'Next: its connection' : SIGNIN.includes(draft.kind) ? 'Next: sign in' : 'Add source'}
        </button>
      </div>
    </form>
  )
}

type BrowserProps = { source: SourceInfo; run: Run; onBack: () => void; onMessage: (text: string) => void }

/** A database's schemas and tables, read from its catalogue, to tick the ones to import. */
function Browser({ source, run, onBack, onMessage }: BrowserProps) {
  const [schemas, setSchemas] = useState<BrowseSchema[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [open, setOpen] = useState<Set<string>>(new Set())
  const [filter, setFilter] = useState('')
  const [previewing, setPreviewing] = useState(false)

  const load = async () => {
    setLoading(true)
    setError(null)
    try {
      const result = await api.browseSource(source.name)
      setSchemas(result.schemas)
      // Tables already in the model start ticked, so a re-import keeps them up to date.
      setPicked(new Set(result.schemas.flatMap((s) => s.tables.filter((t) => t.in_model).map((t) => `${s.name}.${t.name}`))))
      setOpen(new Set(result.schemas.length === 1 ? [result.schemas[0].name] : []))
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  const shown = useMemo(() => {
    const text = filter.trim().toLowerCase()
    return (schemas ?? [])
      .map((s) => ({ ...s, tables: s.tables.filter((t) => !text || t.name.toLowerCase().includes(text)) }))
      .filter((s) => s.tables.length > 0)
  }, [schemas, filter])

  const toggle = (key: string, on: boolean) => {
    const next = new Set(picked)
    if (on) next.add(key)
    else next.delete(key)
    setPicked(next)
    setPreviewing(false)
  }

  return (
    <div className="sources">
      <BackBar onBack={onBack} title={source.name} />
      <h3 className="section__title">Tables in {source.name}</h3>
      <code className="sources__from">{source.from}</code>
      {!schemas && (
        <>
          <p className="muted small">
            Reads the database's catalogue (schemas, tables, columns and keys), not its rows. It connects with the
            {SIGNIN.includes(source.kind ?? '') ? 'sign-in you gave it.' : 'credentials in your environment.'}
          </p>
          <button className="button button--small button--primary" onClick={load} disabled={loading}>
            {loading ? 'Connecting…' : 'Connect and list tables'}
          </button>
        </>
      )}
      {error && <p className="issue issue--error">{error}</p>}
      {schemas && (
        <>
          <input
            className="input input--search"
            type="search"
            placeholder="Find a table"
            aria-label="Find a table"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
          <ul className="browser">
            {shown.map((schema) => {
              const keys = schema.tables.map((t) => `${schema.name}.${t.name}`)
              const all = keys.every((k) => picked.has(k))
              const expanded = open.has(schema.name) || Boolean(filter.trim())
              return (
                <li key={schema.name}>
                  <div className="browser__schema">
                    <button
                      className="link-button"
                      aria-expanded={expanded}
                      onClick={() => {
                        const next = new Set(open)
                        if (expanded) next.delete(schema.name)
                        else next.add(schema.name)
                        setOpen(next)
                      }}
                    >
                      {expanded ? '▾' : '▸'} {schema.name}
                    </button>
                    <span className="muted small">
                      {schema.tables.length} {schema.tables.length === 1 ? 'table' : 'tables'}
                    </span>
                    <label className="small">
                      <input
                        type="checkbox"
                        checked={all}
                        onChange={(e) => {
                          const next = new Set(picked)
                          for (const k of keys) {
                            if (e.target.checked) next.add(k)
                            else next.delete(k)
                          }
                          setPicked(next)
                          setPreviewing(false)
                        }}
                      />{' '}
                      all
                    </label>
                  </div>
                  {expanded && (
                    <ul className="browser__tables">
                      {schema.tables.map((t) => {
                        const key = `${schema.name}.${t.name}`
                        return (
                          <li key={key}>
                            <details>
                              <summary>
                                <input
                                  type="checkbox"
                                  aria-label={`Import ${key}`}
                                  checked={picked.has(key)}
                                  onClick={(e) => e.stopPropagation()}
                                  onChange={(e) => toggle(key, e.target.checked)}
                                />
                                <code>{t.name}</code>
                                <span className="muted small">{t.columns.length} columns</span>
                                {t.in_model && <span className="badge badge--neutral">in model</span>}
                              </summary>
                              {t.description && <p className="muted small">{t.description}</p>}
                              <ul className="browser__columns">
                                {t.columns.map((c) => (
                                  <li key={c.name}>
                                    <span>{c.primary_key ? 'PK' : ''}</span>
                                    <code>{c.name}</code>
                                    <span className="muted">
                                      {c.type.toLowerCase()}
                                      {c.nullable ? '' : ' not null'}
                                    </span>
                                  </li>
                                ))}
                              </ul>
                            </details>
                          </li>
                        )
                      })}
                    </ul>
                  )}
                </li>
              )
            })}
          </ul>
          <div className="sources__actions">
            <span className="muted small">{picked.size} picked</span>
            <button
              className="button button--small button--primary"
              disabled={picked.size === 0}
              onClick={() => setPreviewing(true)}
            >
              Preview import
            </button>
          </div>
          {previewing && (
            <ImportPreview
              key={[...picked].sort().join()}
              source={source}
              tables={[...picked]}
              run={run}
              onDone={(text) => {
                onMessage(text)
                setPreviewing(false)
                load()
              }}
            />
          )}
        </>
      )}
    </div>
  )
}

function summary(report: ImportReport): string[] {
  return [
    report.added_source ? `+ source ${report.source}` : null,
    ...report.added.map((t) => `+ table ${t}`),
    ...report.changed.map((c) => `~ ${c}`),
    ...report.removed_columns.map((c) => `- column ${c}`),
    ...report.removed.map((t) => `- table ${t}`),
    ...report.added_relationships.map((r) => `+ relationship ${r}`),
    ...report.removed_relationships.map((r) => `- relationship ${r}`),
    ...report.missing.map((t) => `? ${t} is no longer in the source; kept`),
  ].filter((line): line is string => Boolean(line))
}

type PreviewProps = { source: SourceInfo; tables: string[] | null; run: Run; onDone: (message: string) => void }

/** What an import would change, then the button that does it. */
function ImportPreview({ source, tables, run, onDone }: PreviewProps) {
  const [reports, setReports] = useState<ImportReport[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const key = tables ? tables.join() : null

  useEffect(() => {
    let current = true
    api
      .previewImport(source.name, key === null ? null : key.split(','))
      .then((result) => current && setReports(result.reports))
      .catch((e) => current && setError(e instanceof Error ? e.message : String(e)))
    return () => {
      current = false
    }
  }, [source.name, key])

  if (error) return <p className="issue issue--error">{error}</p>
  if (!reports) return <p className="muted">Reading {source.name}…</p>
  const lines = reports.flatMap(summary)
  const problems = reports.flatMap((r) => r.diagnostics)
  const blocked = problems.some((d) => d.level === 'error')
  const changes = reports.some((r) => r.has_changes)
  return (
    <div className="import-preview">
      {lines.length === 0 ? (
        <p className="muted">No changes: the model already matches {tables ? 'these tables' : source.name}.</p>
      ) : (
        <ul className="import-preview__lines">
          {lines.map((line, i) => (
            <li key={i} className={`import-preview__line import-preview__line--${line[0] === '+' ? 'add' : line[0] === '-' ? 'remove' : 'change'}`}>
              {line}
            </li>
          ))}
        </ul>
      )}
      {problems.length > 0 && (
        <ul className="issues">
          {problems.map((d, i) => (
            <li key={i} className={`issue issue--${d.level}`}>
              <span className="issue__code">{d.code}</span> {d.message}
            </li>
          ))}
        </ul>
      )}
      {changes && (
        <button
          className="button button--small button--primary"
          disabled={blocked}
          onClick={async () => {
            if (await run(() => api.importSource(source.name, tables))) {
              onDone(`Imported ${source.name}: ${lines.length} change${lines.length === 1 ? '' : 's'} saved to model/.`)
            }
          }}
        >
          Import into the model
        </button>
      )}
    </div>
  )
}
