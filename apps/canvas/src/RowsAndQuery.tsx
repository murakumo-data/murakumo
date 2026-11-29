import { Plus, Trash2, X } from 'lucide-react'
import { useEffect, useState } from 'react'

import { api, type Entity, type State } from './api'

type Run = (action: () => Promise<State>) => Promise<boolean>
type Rows = { where: string[]; one_per: string[]; latest_by: string[]; distinct: boolean }
type Repeats = 'all' | 'distinct' | 'per_key'

const EMPTY: Rows = { where: [], one_per: [], latest_by: [], distinct: false }

/** How a modelled table is made: column by column from its mappings, or from a SQL query; and
 * which rows it keeps: conditions every row must meet, and one row per key, the newest. */
export function RowsAndQuery({ entity, run, disabled }: { entity: Entity; run: Run; disabled: boolean }) {
  const save = (changes: Record<string, unknown>) => run(() => api.updateEntity(entity.id, changes))
  const rows: Rows = { ...EMPTY, ...(entity.rows ?? {}) }
  const saveRows = (next: Rows) =>
    save({ rows: next.where.length || next.one_per.length || next.distinct ? next : null })
  const fromSql = entity.sql !== null && entity.sql !== undefined
  const [condition, setCondition] = useState('')

  return (
    <section className="section rows-query">
      <h3 className="section__title">Built from</h3>
      <div className="rows-query__choice" role="radiogroup" aria-label="Built from">
        <label className="row small">
          <input type="radio" checked={!fromSql} disabled={disabled} onChange={() => save({ sql: null })} /> Its columns&apos; mappings,
          one by one
        </label>
        <label className="row small">
          <input
            type="radio"
            checked={fromSql}
            disabled={disabled}
            onChange={() => save({ sql: entity.sql || 'select\n  \nfrom ' })}
          />{' '}
          A SQL query
        </label>
      </div>
      {fromSql && <QueryEditor entity={entity} run={run} disabled={disabled} />}

      <h3 className="section__title">Rows</h3>
      {fromSql ? (
        <p className="muted small">
          Write conditions in the query&apos;s <code>WHERE</code>, and <code>SELECT DISTINCT</code> drops repeated rows,
          as it would anywhere.
        </p>
      ) : (
        <>
          <p className="muted small">
            Keep only the rows that meet every condition. Write each like a calculated column, as{' '}
            <code>table.column</code>, such as <code>companies.company_status = &apos;active&apos;</code>.
          </p>
          <ul className="rows-query__conditions">
            {rows.where.map((text, i) => (
              <li key={`${i}-${text}`}>
                <code>{text}</code>
                {!disabled && (
                  <button
                    className="icon-button"
                    aria-label={`Remove the condition ${text}`}
                    onClick={() => saveRows({ ...rows, where: rows.where.filter((_, j) => j !== i) })}
                  >
                    <Trash2 size={13} />
                  </button>
                )}
              </li>
            ))}
          </ul>
          {!disabled && (
            <form
              className="rows-query__add"
              onSubmit={(e) => {
                e.preventDefault()
                if (!condition.trim()) return
                saveRows({ ...rows, where: [...rows.where, condition.trim()] })
                setCondition('')
              }}
            >
              <input
                className="input"
                aria-label="A condition rows must meet"
                placeholder="e.g. companies.company_status = 'active'"
                value={condition}
                onChange={(e) => setCondition(e.target.value)}
              />
              <button type="submit" className="button button--small" disabled={!condition.trim()}>
                <Plus size={13} /> Add
              </button>
            </form>
          )}
        </>
      )}
      <Repeated entity={entity} rows={rows} saveRows={saveRows} disabled={disabled} />
    </section>
  )
}

/** Repeated rows: keep them all, drop rows that repeat another in every column (DISTINCT), or keep
 * one row per key, the newest. Columns are picked from a list, so a wide table stays tidy. */
function Repeated({
  entity,
  rows,
  saveRows,
  disabled,
}: {
  entity: Entity
  rows: Rows
  saveRows: (next: Rows) => Promise<boolean>
  disabled: boolean
}) {
  const saved: Repeats = rows.one_per.length ? 'per_key' : rows.distinct ? 'distinct' : 'all'
  const [picked, setPicked] = useState<Repeats>(saved)
  useEffect(() => setPicked(saved), [saved])
  const choose = (next: Repeats) => {
    setPicked(next)
    if (next === 'all') void saveRows({ ...rows, distinct: false, one_per: [], latest_by: [] })
    if (next === 'distinct') void saveRows({ ...rows, distinct: true, one_per: [], latest_by: [] })
    // One per key is saved once a column is picked
  }
  const others = entity.attributes.filter((a) => !rows.one_per.includes(a.name))
  const CHOICES: [Repeats, string, string][] = [
    ['all', 'Keep all', 'Every row, repeats included'],
    ['distinct', 'Distinct', 'Rows that repeat another in every column, once (SELECT DISTINCT)'],
    ['per_key', 'One per key', 'One row for each value of the columns you pick, the newest'],
  ]
  return (
    <div className="rows-query__repeats">
      <p className="small rows-query__label">Repeated rows</p>
      <div className="segmented" role="radiogroup" aria-label="Repeated rows">
        {CHOICES.map(([value, label, title]) => (
          <button
            key={value}
            type="button"
            role="radio"
            aria-checked={picked === value}
            title={title}
            disabled={disabled}
            className={`segmented__button segmented__button--text${picked === value ? ' segmented__button--on' : ''}`}
            onClick={() => choose(value)}
          >
            {label}
          </button>
        ))}
      </div>
      <p className="muted small">{CHOICES.find(([value]) => value === picked)?.[2]}.</p>
      {picked === 'per_key' && (
        <>
          <div className="rows-query__keys">
            {rows.one_per.map((name) => (
              <span key={name} className="chip chip--small rows-query__key">
                {name}
                {!disabled && (
                  <button
                    className="icon-button"
                    aria-label={`Stop keeping one row per ${name}`}
                    onClick={() =>
                      saveRows({
                        ...rows,
                        distinct: false,
                        one_per: rows.one_per.filter((n) => n !== name),
                        latest_by: rows.one_per.length === 1 ? [] : rows.latest_by,
                      })
                    }
                  >
                    <X size={11} />
                  </button>
                )}
              </span>
            ))}
            {!disabled && others.length > 0 && (
              <select
                className="input input--small"
                aria-label="Add a key column"
                value=""
                onChange={(e) =>
                  e.target.value &&
                  saveRows({
                    ...rows,
                    distinct: false,
                    one_per: [...rows.one_per, e.target.value],
                    latest_by: rows.latest_by.filter((n) => n !== e.target.value),
                  })
                }
              >
                <option value="">{rows.one_per.length ? '+ another column' : '+ pick a key column'}</option>
                {others.map((a) => (
                  <option key={a.id} value={a.name}>
                    {a.name}
                  </option>
                ))}
              </select>
            )}
          </div>
          {rows.one_per.length > 0 && (
            <label className="row small rows-query__newest">
              <span>Newest by</span>
              <select
                className="input input--small"
                disabled={disabled}
                value={rows.latest_by[0] ?? ''}
                onChange={(e) => saveRows({ ...rows, latest_by: e.target.value ? [e.target.value] : [] })}
              >
                <option value="">when it was loaded</option>
                {others.map((a) => (
                  <option key={a.id} value={a.name}>
                    {a.name}
                  </option>
                ))}
              </select>
            </label>
          )}
        </>
      )}
    </div>
  )
}

/** The table's query: checked as it is written (the columns it gives, and their types), saved on
 * demand, and its columns offered as the table's own. */
function QueryEditor({ entity, run, disabled }: { entity: Entity; run: Run; disabled: boolean }) {
  const [text, setText] = useState(entity.sql ?? '')
  const [found, setFound] = useState<{ name: string; type: string }[] | null>(null)
  const [problem, setProblem] = useState<string | null>(null)
  useEffect(() => setText(entity.sql ?? ''), [entity.sql])
  useEffect(() => {
    if (!text.trim()) return
    const timer = window.setTimeout(() => {
      api.queryColumns(text, entity.name).then(
        (r) => {
          setFound(r.columns)
          setProblem(null)
        },
        (e) => {
          setFound(null)
          setProblem(e instanceof Error ? e.message : String(e))
        },
      )
    }, 400)
    return () => window.clearTimeout(timer)
  }, [text, entity.name])
  const have = new Set(entity.attributes.map((a) => a.name.toLowerCase()))
  const missing = (found ?? []).filter((c) => !have.has(c.name.toLowerCase()))
  const extra = found ? entity.attributes.filter((a) => !found.some((c) => c.name.toLowerCase() === a.name.toLowerCase())) : []
  return (
    <div className="rows-query__sql">
      <p className="muted small">
        One SELECT over other tables by name (raw tables are read as their staging views), in DuckDB&apos;s SQL: Murakumo
        writes it for your warehouse. Name every column with AS.
      </p>
      <textarea
        className="input rows-query__editor"
        aria-label={`${entity.name} query`}
        rows={8}
        spellCheck={false}
        disabled={disabled}
        value={text}
        onChange={(e) => setText(e.target.value)}
      />
      {problem && <p className="stack__problem stack__problem--error">{problem}</p>}
      {found && (
        <p className="muted small">
          Gives {found.map((c) => `${c.name} (${c.type})`).join(', ')}.
          {extra.length > 0 && ` Not given: ${extra.map((a) => a.name).join(', ')}.`}
        </p>
      )}
      <div className="stack__buttons">
        <button
          className="button button--small button--primary"
          disabled={disabled || text === (entity.sql ?? '') || problem !== null}
          title={problem ? 'Fix the query first' : undefined}
          onClick={() => run(() => api.updateEntity(entity.id, { sql: text }))}
        >
          Save the query
        </button>
        {missing.length > 0 && text === (entity.sql ?? '') && (
          <button className="button button--small" disabled={disabled} onClick={() => run(() => api.takeQueryColumns(entity.name))}>
            Add its {missing.length} new {missing.length === 1 ? 'column' : 'columns'}
          </button>
        )}
      </div>
    </div>
  )
}
