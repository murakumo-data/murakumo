import { Plus } from 'lucide-react'
import { useEffect, useState } from 'react'

import { api, type JsonKeys, type State } from './api'

type Run = (action: () => Promise<State>) => Promise<boolean>

type Row = { path: string[]; name: string; type: string; picked: boolean; examples: string[]; filled: number | null; added: string | null }

const TYPES = ['string', 'bigint', 'double', 'decimal(18,2)', 'boolean', 'date', 'timestamp', 'timestamp_tz', 'json']

const snake = (text: string) =>
  text
    .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
    .replace(/[^A-Za-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .toLowerCase()

/** Unpack a JSON column into columns of their own, in the staging view. The keys are read from a
 * sample of the loaded table when there is one; any can be typed in. The raw table keeps the JSON. */
export function UnpackDialog({
  entity,
  column,
  types,
  run,
  onClose,
}: {
  entity: string
  column: string
  types: string[]
  run: Run
  onClose: () => void
}) {
  const [found, setFound] = useState<JsonKeys | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [rows, setRows] = useState<Row[]>([])
  const [shape, setShape] = useState<'object' | 'pairs'>('object')
  const [pairs, setPairs] = useState<[string, string]>(['name', 'value'])
  const [typed, setTyped] = useState('')
  const [filter, setFilter] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    api.jsonKeys(entity, column).then(
      (keys) => {
        setFound(keys)
        setShape(keys.shape)
        if (keys.pairs) setPairs(keys.pairs)
        setRows(keys.keys.map((k) => ({ ...k, picked: false })))
      },
      (e) => setNote(e instanceof Error ? e.message : String(e)),
    )
  }, [entity, column])

  const addTyped = () => {
    const text = typed.trim()
    if (!text) return
    const path = shape === 'pairs' ? [text] : text.split('.').map((p) => p.trim()).filter(Boolean)
    setRows([...rows, { path, name: snake(path.join('_')), type: 'string', picked: true, examples: [], filled: null, added: null }])
    setTyped('')
  }
  const update = (i: number, changes: Partial<Row>) => setRows(rows.map((r, j) => (j === i ? { ...r, ...changes } : r)))
  const picked = rows.filter((r) => r.picked && !r.added)
  const shown = rows
    .map((r, i) => ({ r, i }))
    .filter(({ r }) => !filter.trim() || r.path.join('.').toLowerCase().includes(filter.trim().toLowerCase()))
  const allOn = shown.filter(({ r }) => !r.added).every(({ r }) => r.picked)

  const save = async () => {
    setBusy(true)
    setError(null)
    try {
      const ok = await run(() =>
        api.unpack(
          entity,
          column,
          picked.map((r) => ({ path: r.path, name: r.name, type: r.type })),
          shape === 'pairs' ? pairs : null,
        ),
      )
      if (ok) onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="dialog-backdrop" onClick={onClose}>
      <div className="dialog dialog--wide unpack" role="dialog" aria-label={`Unpack ${column}`} onClick={(e) => e.stopPropagation()}>
        <h2>
          Unpack <code>{column}</code> into columns
        </h2>
        <p className="muted small">
          Each value you pick becomes a column of <code>{entity}</code>, read out of the JSON in its staging view: it can be a key,
          take part in relationships and be used further on. The raw table keeps the JSON as it came. A value that is not of the
          column’s type is left empty rather than failing the build.
        </p>
        {found ? (
          <p className="muted small">
            Read from {found.rows} loaded {found.rows === 1 ? 'row' : 'rows'}:{' '}
            {found.shape === 'pairs' ? (
              <>
                a list of name/value pairs (<code>{found.pairs?.[0]}</code>, <code>{found.pairs?.[1]}</code>)
              </>
            ) : (
              'an object, nested keys shown as a.b'
            )}
            .
          </p>
        ) : note ? (
          <p className="muted small">{note}</p>
        ) : (
          <p className="muted small">Reading a sample of {column}…</p>
        )}
        {!found && (
          <div className="unpack__shape">
            <label className="row">
              <input type="radio" checked={shape === 'object'} onChange={() => setShape('object')} /> An object:{' '}
              <code>{'{"Loan Amount": 100}'}</code>
            </label>
            <label className="row">
              <input type="radio" checked={shape === 'pairs'} onChange={() => setShape('pairs')} /> Name/value pairs:{' '}
              <code>{'[{"name": "Loan Amount", "value": 100}]'}</code>
            </label>
            {shape === 'pairs' && (
              <div className="row">
                <span className="muted small">Fields</span>
                <input className="input input--small" aria-label="Name field" value={pairs[0]} onChange={(e) => setPairs([e.target.value, pairs[1]])} />
                <input className="input input--small" aria-label="Value field" value={pairs[1]} onChange={(e) => setPairs([pairs[0], e.target.value])} />
              </div>
            )}
          </div>
        )}
        {rows.length > 8 && (
          <input className="input" placeholder={`Filter ${rows.length} keys`} value={filter} onChange={(e) => setFilter(e.target.value)} />
        )}
        {rows.length > 0 && (
          <table className="unpack__table">
            <thead>
              <tr>
                <th>
                  <input
                    type="checkbox"
                    aria-label="Pick all"
                    checked={allOn}
                    onChange={(e) => {
                      const on = e.target.checked
                      const ids = new Set(shown.map(({ i }) => i))
                      setRows(rows.map((r, i) => (ids.has(i) && !r.added ? { ...r, picked: on } : r)))
                    }}
                  />
                </th>
                <th>{shape === 'pairs' ? 'Name' : 'Key'}</th>
                <th>Column</th>
                <th>Type</th>
                <th>Seen</th>
              </tr>
            </thead>
            <tbody>
              {shown.map(({ r, i }) => (
                <tr key={`${r.path.join('\u0001')}-${i}`} className={r.added ? 'unpack__row--added' : undefined}>
                  <td>
                    <input
                      type="checkbox"
                      aria-label={`Unpack ${r.path.join('.')}`}
                      checked={r.picked || Boolean(r.added)}
                      disabled={Boolean(r.added)}
                      onChange={(e) => update(i, { picked: e.target.checked })}
                    />
                  </td>
                  <td>
                    <code>{r.path.join('.')}</code>
                  </td>
                  <td>
                    {r.added ? (
                      <span className="muted small">already {r.added}</span>
                    ) : (
                      <input className="input input--small" aria-label={`Name for ${r.path.join('.')}`} value={r.name} onChange={(e) => update(i, { name: e.target.value })} />
                    )}
                  </td>
                  <td>
                    <select className="input input--small" aria-label={`Type of ${r.path.join('.')}`} value={r.type} disabled={Boolean(r.added)} onChange={(e) => update(i, { type: e.target.value })}>
                      {[...new Set([r.type, ...TYPES, ...types])].map((t) => (
                        <option key={t} value={t}>
                          {t}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td className="muted small">
                    {r.filled !== null && `${Math.round(r.filled * 100)}%`}
                    {r.examples.length > 0 && (
                      <>
                        {' '}
                        <code title={r.examples.join('\n')}>{r.examples[0]}</code>
                      </>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <form
          className="row unpack__add"
          onSubmit={(e) => {
            e.preventDefault()
            addTyped()
          }}
        >
          <input
            className="input"
            placeholder={shape === 'pairs' ? 'Another name, e.g. Loan Amount' : 'Another key, e.g. Loan Amount or customer.id'}
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
          />
          <button type="submit" className="button button--small" disabled={!typed.trim()}>
            <Plus size={13} /> Add
          </button>
        </form>
        {error && <p className="stack__problem stack__problem--error">{error}</p>}
        <div className="dialog__actions">
          <button className="button button--small" onClick={onClose}>
            Cancel
          </button>
          <button className="button button--small button--primary" disabled={busy || picked.length === 0} onClick={save}>
            {busy ? 'Adding…' : `Add ${picked.length} ${picked.length === 1 ? 'column' : 'columns'}`}
          </button>
        </div>
      </div>
    </div>
  )
}
