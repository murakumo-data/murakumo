import { Download, Upload as UploadIcon } from 'lucide-react'
import { useEffect, useState } from 'react'

import { api, type Connection, type State, type Upload } from './api'
import { UploadButton } from './Build'
import { SAMPLE_CHOICES, sampleable } from './sample'

// Loading the raw tables, two ways: fetch them straight from a source Murakumo is connected to, or
// load a file you have (CSV, JSON, Parquet, Excel) into one raw table. A database or Snowflake
// table can be huge, so those start with a sample of its first rows: enough to see what each column
// holds and model from, quickly. Every row comes later, from the same dialog or a schedule.

type StartJob = (kind: string, options?: Record<string, unknown>, here?: boolean) => Promise<unknown>

export function LoadDialog({
  state,
  connected,
  only,
  startJob,
  onClose,
}: {
  state: State
  connected: string[]
  only?: string // one source only, from its own Fetch and load
  startJob: StartJob
  onClose: () => void
}) {
  const [connections, setConnections] = useState<Record<string, Connection | null>>({})
  const [rows, setRows] = useState<Record<string, number>>({})
  const [file, setFile] = useState<Upload | null>(null)
  const [table, setTable] = useState('')
  useEffect(() => {
    api.stack().then((info) => setConnections(Object.fromEntries(info.sources.map((s) => [s.name, s.connection]))), () => {})
  }, [])

  const raw = (state.model?.entities ?? []).filter((e) => e.layer === 'raw')
  const sources = (only ? [only] : connected).map((name) => {
    const kind = connections[name]?.kind ?? state.sources.find((s) => s.name === name)?.kind ?? null
    const tables = raw.filter((e) => (e.source ?? '').toLowerCase() === name.toLowerCase()).length
    return { name, kind, tables, sample: sampleable(kind) }
  })
  const rowsOf = (name: string) => rows[name] ?? SAMPLE_CHOICES[0].rows

  const fetch = async (name: string, sample: boolean) => {
    const options: Record<string, unknown> = { source: name, load: true }
    if (sample && rowsOf(name)) options.rows = rowsOf(name)
    if (await startJob('ingest', options)) onClose()
  }

  return (
    <div className="dialog-backdrop" onClick={onClose}>
      <div className="dialog dialog--wide load-data" role="dialog" aria-label="Load raw data" onClick={(e) => e.stopPropagation()}>
        <h2>{only ? `Fetch and load ${only}` : 'Load raw data'}</h2>
        <p className="muted small">
          Fills the raw tables so you can look at the data before you model the rest. Only the raw tables: nothing else is built.
        </p>

        {sources.length > 0 && (
          <fieldset className="build__group">
            <legend>Straight from the source</legend>
            {sources.map((s) => (
              <div key={s.name} className="load-data__source">
                <div className="load-data__head">
                  <strong>{s.name}</strong>
                  {s.kind && <span className="badge badge--neutral">{s.kind}</span>}
                  <span className="muted small">
                    {s.tables} raw table{s.tables === 1 ? '' : 's'}
                  </span>
                </div>
                {s.sample ? (
                  <select
                    className="input"
                    aria-label={`Rows to fetch from ${s.name}`}
                    value={rowsOf(s.name)}
                    onChange={(e) => setRows({ ...rows, [s.name]: Number(e.target.value) })}
                  >
                    {SAMPLE_CHOICES.map((c) => (
                      <option key={c.rows} value={c.rows}>
                        {c.label}
                      </option>
                    ))}
                  </select>
                ) : (
                  <p className="muted small">Fetches every row the first time, then only what changed.</p>
                )}
                <button
                  className="button button--small button--primary"
                  title={`murakumo ingest --source ${s.name} --load${s.sample && rowsOf(s.name) ? ` --rows ${rowsOf(s.name)}` : ''}`}
                  onClick={() => fetch(s.name, s.sample)}
                >
                  <Download size={13} /> Fetch and load {s.name}
                </button>
              </div>
            ))}
            {sources.some((s) => s.sample) && (
              <p className="muted small">
                A sample replaces the last one, so fetching it again does not add the same rows twice. Fetching every row later replaces the
                sample.
              </p>
            )}
          </fieldset>
        )}

        {!only && (
          <fieldset className="build__group">
            <legend>{sources.length ? 'Or from a file you have' : 'From a file you have'}</legend>
            {raw.length === 0 ? (
              <p className="muted small">The model has no raw tables yet: add one first.</p>
            ) : (
              <>
                <div className="load-data__file">
                  <UploadButton
                    label={file ? 'Choose another file…' : 'Choose a file…'}
                    accept=".csv,.tsv,.json,.jsonl,.parquet,.xlsx"
                    onAdded={(upload) => {
                      setFile(upload)
                      const stem = upload.name.replace(/\.[^.]+$/, '').toLowerCase()
                      const match = raw.find((e) => stem.startsWith(e.name.toLowerCase()))
                      if (match && !table) setTable(match.name)
                    }}
                  />
                  {file && <code>{file.name}</code>}
                </div>
                <label className="build__row">
                  <span>Into</span>
                  <select className="input" aria-label="Raw table to load the file into" value={table} onChange={(e) => setTable(e.target.value)}>
                    <option value="">Choose a raw table</option>
                    {raw.map((e) => (
                      <option key={e.id} value={e.name}>
                        {e.name}
                        {e.source ? ` (${e.source})` : ''}
                      </option>
                    ))}
                  </select>
                </label>
                <p className="muted small">CSV, JSON, Parquet or Excel; kept in data/, which git ignores. Its columns are matched to the table’s by name.</p>
                <button
                  className="button button--small button--primary"
                  disabled={!file || !table}
                  onClick={async () => {
                    if (await startJob('build', { raw_only: true, data: { [table]: file!.path } })) onClose()
                  }}
                >
                  <UploadIcon size={13} /> Load {file ? file.name : 'the file'}
                  {table ? ` into ${table}` : ''}
                </button>
              </>
            )}
          </fieldset>
        )}

        <div className="dialog__actions">
          <button type="button" className="button" onClick={onClose}>
            Close
          </button>
        </div>
      </div>
    </div>
  )
}
