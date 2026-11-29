import { useMemo, useRef, useState, type ReactNode } from 'react'
import { ChevronDown } from 'lucide-react'

import { api, impactText, previewOf, type Attribute, type Diagnostic, type Entity, type ImpactReport, type Relationship, type State } from './api'
import { EntityCodeView } from './Code'
import { ExpressionEditor } from './ExpressionEditor'
import { ComboInput, Row, SelectField, TextField } from './Field'
import { DiagramChips } from './Diagrams'
import { ColumnValues, DataTab, RelatedColumns } from './Explore'
import { primaryKey } from './column-rank'
import { ColumnSearch } from './ColumnSearch'
import { UnpackDialog } from './Unpack'
import { RowsAndQuery } from './RowsAndQuery'
import { SuggestedRelationships } from './SuggestedRelationships'
import { KIND_WORDS, LAYER_WORDS, useMode } from './mode'
import { LabelSelect } from './Labels'
import { QualitySection } from './Rules'

type Run = (action: () => Promise<State>) => Promise<boolean>

/** Run an edit, asking first when it would break something downstream (and always, with `ask`). */
async function careful(run: Run, action: () => Promise<State>, ask?: string): Promise<boolean> {
  let report: ImpactReport | null = null
  try {
    report = await previewOf(action)
  } catch {
    // A preview that fails is reported by the edit itself below.
  }
  if (report?.worst === 'breaking') {
    if (!window.confirm(impactText(report))) return false
  } else if (ask && !window.confirm(ask)) {
    return false
  }
  return run(action)
}

function Issues({ diagnostics }: { diagnostics: Diagnostic[] }) {
  if (diagnostics.length === 0) return null
  return (
    <ul className="issues">
      {diagnostics.map((d, i) => (
        <li key={i} className={`issue issue--${d.level}`}>
          <span className="issue__code">{d.code}</span> {d.message}
          {d.where && <span className="issue__where"> ({d.where})</span>}
        </li>
      ))}
    </ul>
  )
}

type LineageTarget = { entity: string; column: string | null } | null

type EntityProps = {
  state: State
  entity: Entity
  column?: string | null // the id of a column clicked on the canvas: its details show first
  onColumn?: (column: string | null) => void
  run: Run
  diagnostics: Diagnostic[]
  generatedRevision: string
  lineageOf: LineageTarget
  onLineage: (target: LineageTarget) => void
  onJob: (kind: string, options: Record<string, unknown>) => void // start a long command (backfill)
  onQuery?: (entity: string, sql?: string) => void // open the table (or a query on it) in the query console
  onLoadRaw?: () => void // open the Build dialog to load the raw tables only
}

export function EntityPanel(props: EntityProps) {
  const { state, entity, column, onColumn, run, diagnostics, generatedRevision, lineageOf, onLineage, onJob, onQuery, onLoadRaw } = props
  const simple = useMode() === 'simple'
  const [tab, setTab] = useState<'model' | 'data' | 'code'>(simple ? 'data' : 'model')
  const issues = diagnostics.filter((d) => d.entity_id === entity.id)
  const picked = column ? entity.attributes.find((a) => a.id === column) : undefined
  return (
    <>
      {/* The tabs stay at the top while the panel scrolls. */}
      <div className="tabs inspector__tabs" role="tablist">
        <button role="tab" aria-selected={tab === 'model'} className="tab" onClick={() => setTab('model')}>
          Model
        </button>
        <button role="tab" aria-selected={tab === 'data'} className="tab" onClick={() => setTab('data')}>
          Data
        </button>
        <button role="tab" aria-selected={tab === 'code'} className="tab" onClick={() => setTab('code')}>
          Code
        </button>
        {onQuery && (
          <button className="button button--small tabs__action" onClick={() => onQuery(entity.name)} title="Preview its data in the query console">
            Query
          </button>
        )}
      </div>
      <div className={tab === 'code' ? 'panel__body panel__body--wide' : 'panel__body'}>
        {tab === 'data' ? (
          <>
            <div className="panel__heading">
              <span className={`dot dot--${entity.layer}`} />
              <code className="panel__title">{entity.name}</code>
            </div>
            <DataTab state={state} entity={entity} onLoadRaw={onLoadRaw} onQuery={onQuery} />
          </>
        ) : tab === 'model' ? (
          <>
            {picked && (
              <ColumnDetails
                key={picked.id}
                state={state}
                entity={entity}
                column={picked}
                run={run}
                diagnostics={issues.filter((d) => d.column_id === picked.id)}
                lineageOf={lineageOf}
                onLineage={onLineage}
                onClose={() => onColumn?.(null)}
              />
            )}
            <EntityForm state={state} entity={entity} run={run} issues={issues} lineageOf={lineageOf} onLineage={onLineage} onJob={onJob} />
          </>
        ) : (
          <>
            <div className="panel__heading">
              <span className={`dot dot--${entity.layer}`} />
              <code className="panel__title">{entity.name}</code>
            </div>
            <Issues diagnostics={issues} />
            <EntityCodeView entityId={entity.id} revision={`${generatedRevision}:${state.revision}`} />
          </>
        )}
      </div>
    </>
  )
}

/** One column, clicked on the canvas: what it is, where it comes from, what joins on it, what
 * checks it and what is made from it. */
function ColumnDetails(props: {
  state: State
  entity: Entity
  column: Attribute
  run: Run
  diagnostics: Diagnostic[]
  lineageOf: LineageTarget
  onLineage: (target: LineageTarget) => void
  onClose: () => void
}) {
  const { state, entity, column, run, diagnostics, lineageOf, onLineage, onClose } = props
  const disabled = !state.editable
  const [unpacking, setUnpacking] = useState(false)
  const saveColumn = (changes: Record<string, unknown>) => careful(run, () => api.updateColumn(entity.id, column.id, changes))
  const lower = column.name.toLowerCase()
  const mapping = entity.mappings.find((m) => m.target.toLowerCase() === lower)
  const ref = `${entity.name}.${column.name}`.toLowerCase()
  const usedBy = (state.model?.entities ?? []).flatMap((e) =>
    e.mappings.filter((m) => m.sources.some((source) => source.toLowerCase() === ref)).map((m) => `${e.name}.${m.target}`),
  )
  const joins = (state.model?.relationships ?? []).flatMap((r) =>
    r.keys
      .filter(
        (k) =>
          (r.from.toLowerCase() === entity.name.toLowerCase() && k.from.toLowerCase() === lower) ||
          (r.to.toLowerCase() === entity.name.toLowerCase() && k.to.toLowerCase() === lower),
      )
      .map((k) => `${r.from}.${k.from} → ${r.to}.${k.to}${r.role ? ` (${r.role})` : ''}`),
  )
  const rules = (column.tests ?? []).map((rule) => rule.type.replace(/_/g, ' '))
  const showing = lineageOf?.entity === entity.name && lineageOf.column === column.name
  const unpackable =
    entity.layer === 'raw' && !column.from_json && /^(json|struct|array|string|varchar|text)/i.test(column.type)
  return (
    <section className="column-details" aria-label={`Column ${column.name}`}>
      {unpacking && (
        <UnpackDialog entity={entity.name} column={column.name} types={state.choices.types} run={run} onClose={() => setUnpacking(false)} />
      )}
      <div className="column-details__head">
        <code className="panel__title">{column.name}</code>
        <span className="muted small">in {entity.name}</span>
        <button className="icon-button column-details__close" aria-label="Close the column's details" title="Close" onClick={onClose}>
          ×
        </button>
      </div>
      <Issues diagnostics={diagnostics} />
      <dl className="column-details__facts">
        <dt>Type</dt>
        <dd>
          <TextField label={`${column.name} type`} value={column.type} options={state.choices.types} disabled={disabled} onSave={(type) => type && saveColumn({ type })} />
        </dd>
        <dt>Key</dt>
        <dd>
          <SelectField
            label={`${column.name} key`}
            value={column.key ?? 'none'}
            options={['none', 'primary', 'natural', 'surrogate']}
            disabled={disabled}
            onSave={(value) => saveColumn({ key: value && value !== 'none' ? value : null })}
          />
          {column.key === 'surrogate' && entity.layer !== 'raw' && (
            <span className="muted small"> A hash of what it is mapped to, or of the natural key: made for you.</span>
          )}
        </dd>
        {column.from_json && (
          <>
            <dt>Unpacked from</dt>
            <dd>
              <code>{column.from_json.column}</code> › <code>{column.from_json.path.join(' › ')}</code>
              <span className="muted small">
                {' '}
                {column.from_json.pairs ? 'by name, in a list of pairs; ' : ''}in the staging view, not stored in raw
              </span>
            </dd>
          </>
        )}
        <dt>Empty</dt>
        <dd>{column.nullable ? 'allowed' : 'never (not null)'}</dd>
        {(column.pii || column.classification) && (
          <>
            <dt>Sensitive</dt>
            <dd>{[column.pii ? 'personal data' : null, column.classification].filter(Boolean).join(' · ')}</dd>
          </>
        )}
        {column.example && (
          <>
            <dt>Example</dt>
            <dd>
              <code>{column.example}</code>
            </dd>
          </>
        )}
        {entity.layer !== 'raw' && (
          <>
            <dt>Comes from</dt>
            <dd>
              {mapping?.sources.length ? (
                <ul className="column-details__list">
                  {mapping.sources.map((source) => (
                    <li key={source}>
                      <code>{source}</code>
                    </li>
                  ))}
                </ul>
              ) : (
                <span className="column-details__missing">nothing yet: it will be empty</span>
              )}
              {mapping?.expression && <code className="column-details__expression">{mapping.expression}</code>}
            </dd>
          </>
        )}
        <dt>Joins</dt>
        <dd>
          {joins.length ? (
            <ul className="column-details__list">
              {joins.map((j) => (
                <li key={j}>
                  <code>{j}</code>
                </li>
              ))}
            </ul>
          ) : (
            <span className="muted">none</span>
          )}
        </dd>
        <dt>Checks</dt>
        <dd>{rules.length ? rules.join(', ') : <span className="muted">none</span>}</dd>
        <dt>Used by</dt>
        <dd>
          {usedBy.length ? (
            <ul className="column-details__list">
              {usedBy.map((u) => (
                <li key={u}>
                  <code>{u}</code>
                </li>
              ))}
            </ul>
          ) : (
            <span className="muted">no other column yet</span>
          )}
        </dd>
        <dt>Description</dt>
        <dd>
          <TextField
            label={`${column.name} description`}
            value={column.description}
            multiline
            placeholder="What it means"
            disabled={disabled}
            onSave={(description) => saveColumn({ description })}
          />
        </dd>
      </dl>
      <button
        className={showing ? 'button button--small button--active' : 'button button--small'}
        aria-pressed={showing}
        onClick={() => onLineage(showing ? null : { entity: entity.name, column: column.name })}
      >
        ⇄ {showing ? 'Hide its lineage' : 'Show its lineage on the canvas'}
      </button>
      {unpackable && !disabled && (
        <button className="button button--small" onClick={() => setUnpacking(true)} title="Read its values into columns of their own, in staging">
          Unpack into columns…
        </button>
      )}
      <div className="column-details__values">
        <span className="column-details__label">What it holds</span>
        <ColumnValues key={`${entity.name}.${column.name}`} entity={entity.name} column={column.name} />
      </div>
      <RelatedColumns state={state} entity={entity} column={column.name} run={run} />
    </section>
  )
}

/** Settings an engineer sets: shown as they are in Full, kept under a closed Advanced in Simple. */
function Advanced({ what, children }: { what: string; children: ReactNode }) {
  if (useMode() !== 'simple') return <>{children}</>
  return (
    <details className="advanced">
      <summary className="advanced__summary">Advanced: {what.toLowerCase()}</summary>
      {children}
    </details>
  )
}

type FormProps = {
  state: State
  entity: Entity
  run: Run
  issues: Diagnostic[]
  lineageOf: LineageTarget
  onLineage: (target: LineageTarget) => void
  onJob: (kind: string, options: Record<string, unknown>) => void
}

function EntityForm({ state, entity, run, issues, lineageOf, onLineage, onJob }: FormProps) {
  const { choices, editable } = state
  const simple = useMode() === 'simple'
  const disabled = !editable
  const save = (changes: Record<string, unknown>) => careful(run, () => api.updateEntity(entity.id, changes))
  const saveColumn = (columnId: string, changes: Record<string, unknown>) =>
    careful(run, () => api.updateColumn(entity.id, columnId, changes))
  const [column, setColumn] = useState({ name: '', type: 'string' })
  const [search, setSearch] = useState('')
  const [picking, setPicking] = useState(false)
  const [calculating, setCalculating] = useState(false)
  // Several columns chosen at once, to remove them in one change (one undo takes it back).
  const [selecting, setSelecting] = useState(false)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const matches = (name: string) => name.toLowerCase().includes(search.trim().toLowerCase())
  const shown = entity.attributes.filter((a) => matches(a.name))
  const [dragging, setDragging] = useState<string | null>(null)
  const [dropAt, setDropAt] = useState<{ id: string; after: boolean } | null>(null)
  const moving = useRef(false)

  // Columns move by dragging the ⋮⋮ handle, or with Alt+↑/↓ on it. The new order is sent whole.
  const move = (id: string, target: string, after: boolean) => {
    const ids = entity.attributes.map((a) => a.id).filter((x) => x !== id)
    const index = ids.indexOf(target)
    if (index < 0) return
    ids.splice(after ? index + 1 : index, 0, id)
    if (moving.current || ids.join() === entity.attributes.map((a) => a.id).join()) return
    moving.current = true // a second move before this one is saved would start from the old order
    run(() => api.orderColumns(entity.id, ids)).finally(() => (moving.current = false))
  }
  const step = (id: string, by: -1 | 1) => {
    const index = entity.attributes.findIndex((a) => a.id === id)
    const neighbour = entity.attributes[index + by]
    if (neighbour) move(id, neighbour.id, by === 1)
  }

  const addColumn = async () => {
    if (!column.name.trim()) return
    if (await run(() => api.addColumn(entity.id, { name: column.name.trim(), type: column.type.trim() }))) {
      setColumn({ name: '', type: column.type })
    }
  }

  return (
    <>
      <div className="panel__heading">
        <span className={`dot dot--${entity.layer}`} />
        <TextField
          className="input input--title"
          label="Entity name"
          value={entity.name}
          disabled={disabled}
          onSave={(name) => name && save({ name })}
        />
        <button
          className={lineageOf?.entity === entity.name && !lineageOf.column ? 'chip chip--active' : 'chip'}
          title="Show where this table's columns come from and what uses them"
          aria-pressed={lineageOf?.entity === entity.name && !lineageOf.column}
          onClick={() =>
            onLineage(lineageOf?.entity === entity.name && !lineageOf.column ? null : { entity: entity.name, column: null })
          }
        >
          Lineage
        </button>
      </div>
      <Issues diagnostics={issues} />

      <section className="section">
        <Row label="Layer">
          <SelectField label="Layer" value={entity.layer} options={choices.layers} disabled={disabled} onSave={(layer) => save({ layer })} />
        </Row>
        {simple && LAYER_WORDS[entity.layer] && <p className="muted small inspector__hint">{LAYER_WORDS[entity.layer]}.</p>}
        {entity.layer === 'raw' && state.staging?.[entity.name] && (
          <div className="inspector__staging">
            <p className="small">
              <strong>From the source:</strong> loaded as it arrives, into <code>raw_{(entity.source ?? 'raw').toLowerCase()}.{entity.name}</code>.
            </p>
            <p className="small">
              <strong>In staging:</strong> <code>{state.staging[entity.name]}</code>, made from it when you Build, with the column
              names and types set here and its quarantine rules. Relationships drawn from this table are checked there, and every table
              after it reads it.
            </p>
          </div>
        )}
        <Row label={simple ? 'Holds' : 'Kind'}>
          <SelectField label="Kind" value={entity.kind} options={choices.kinds} disabled={disabled} onSave={(kind) => save({ kind })} />
        </Row>
        {simple && KIND_WORDS[entity.kind] && <p className="muted small inspector__hint">{KIND_WORDS[entity.kind]}.</p>}
        <Row label="Source">
          <SelectField
            label="Source"
            value={entity.source}
            options={choices.sources}
            allowEmpty
            disabled={disabled}
            onSave={(source) => save({ source })}
          />
        </Row>
        <Advanced what="How it loads and who sees it">
        {entity.layer === 'raw' && (
          <Row label="New rows">
            <SelectField
              label="How new rows are taken"
              value={entity.load}
              options={['append', 'incremental', 'full', 'cdc', 'streaming']}
              disabled={disabled}
              onSave={(load) => load && save({ load })}
            />
          </Row>
        )}
        {entity.layer !== 'raw' && entity.kind !== 'cumulative' && (
          <Row label="Each run">
            <SelectField
              label="How each run builds it"
              value={entity.load === 'incremental' ? (entity.incremental_by === 'watermark' ? 'watermark' : 'load_time') : 'full'}
              options={['full', 'load_time', 'watermark']}
              disabled={disabled}
              onSave={(choice) =>
                choice &&
                save(choice === 'full' ? { load: 'full' } : { load: 'incremental', incremental_by: choice })
              }
            />
          </Row>
        )}
        {entity.layer !== 'raw' && entity.load === 'incremental' && (
          <p className="muted small inspector__hint">
            {entity.incremental_by === 'watermark'
              ? `Rows newer than the latest ${entity.watermark ?? '(set a watermark column)'} already built.`
              : 'Rows loaded since the last run, late arrivals included; rows built again replace themselves by key.'}{' '}
            Look back{' '}
            <input
              className="input input--narrow"
              inputMode="numeric"
              aria-label="Hours to look back"
              defaultValue={entity.lookback_hours || ''}
              placeholder="0"
              disabled={disabled}
              onBlur={(e) => {
                const hours = Number(e.target.value.replace(/\D/g, '')) || 0
                if (hours !== entity.lookback_hours) save({ lookback_hours: hours })
              }}
            />{' '}
            hours.
          </p>
        )}
        {entity.layer === 'raw' && entity.load === 'cdc' && (
          <>
            <Row label="Operation">
              <SelectField
                label="The column that says what happened to a row"
                value={entity.cdc?.operation ?? null}
                options={entity.attributes.map((a) => a.name)}
                allowEmpty
                disabled={disabled}
                onSave={(operation) =>
                  save({ cdc: { deletes: ['d', 'delete', 'deleted'], order: null, ...entity.cdc, operation } })
                }
              />
            </Row>
            <Row label="Latest by">
              <SelectField
                label="The column that orders a key's changes"
                value={entity.cdc?.order ?? null}
                options={entity.attributes.map((a) => a.name)}
                allowEmpty
                disabled={disabled}
                onSave={(order) =>
                  save({ cdc: { deletes: ['d', 'delete', 'deleted'], operation: null, ...entity.cdc, order } })
                }
              />
            </Row>
          </>
        )}
        {entity.layer === 'raw' && (
          <p className="muted small inspector__hint">
            {entity.load === 'full'
              ? 'Each load replaces the table with every file given (once any changed).'
              : entity.load === 'incremental'
                ? `New rows replace the rows with the same key${entity.watermark ? `, the latest by ${entity.watermark} kept` : ', the latest kept'}.`
                : entity.load === 'cdc'
                  ? `A change feed: every change is kept here. Staging shows each key's latest change, without the rows whose operation is ${(entity.cdc?.deletes ?? ['d', 'delete', 'deleted']).join(', ')}.`
                  : 'New files are added; a file already loaded is skipped.'}
          </p>
        )}
        {(entity.layer === 'marts' || entity.layer === 'semantic') && (
          <>
            <Row label="Rows by">
              <SelectField
                label="The column that decides which rows a role sees"
                value={entity.row_access?.column ?? null}
                options={entity.attributes.map((a) => a.name)}
                allowEmpty
                disabled={disabled}
                onSave={(column) => save({ row_access: column ? { allow: {}, ...entity.row_access, column } : null })}
              />
            </Row>
            {entity.row_access && (
              <>
                <Row label="Roles">
                  <TextField
                    label="Each role and the values it may see"
                    multiline
                    value={Object.entries(entity.row_access.allow)
                      .map(([role, values]) => `${role}: ${values.join(', ')}`)
                      .join('\n')}
                    placeholder={'SALES_EMEA: EMEA, UK'}
                    disabled={disabled}
                    onSave={(text) => {
                      const allow: Record<string, string[]> = {}
                      for (const line of (text ?? '').split('\n')) {
                        const [role, values] = line.split(':')
                        if (role?.trim() && values !== undefined)
                          allow[role.trim()] = values.split(',').map((v) => v.trim()).filter(Boolean)
                      }
                      save({ row_access: { column: entity.row_access!.column, allow } })
                    }}
                  />
                </Row>
                <p className="muted small inspector__hint">
                  One role a line, as ROLE: value, value. A role sees the rows whose {entity.row_access.column} is one of its
                  values; roles that see personal data unmasked see every row; any other role sees none. Snowflake only.
                </p>
              </>
            )}
          </>
        )}
        </Advanced>
        <Row label="Domain">
          <SelectField
            label="Domain"
            value={entity.domain}
            options={[
              ...state.domains.map((d) => d.name),
              ...(entity.domain && !state.domains.some((d) => d.name === entity.domain) ? [entity.domain] : []),
            ]}
            allowEmpty
            disabled={disabled}
            onSave={(domain) => save({ domain })}
          />
        </Row>
        <Row label="Colour">
          <LabelSelect state={state} run={run} entities={[entity]} />
        </Row>
        <Row label="Diagrams">
          <DiagramChips state={state} run={run} entity={entity} />
        </Row>
        {entity.kind === 'cumulative' && (
          <>
            <Row label="Per">
              <TextField
                label="Grain"
                value={entity.grain.join(', ') || null}
                placeholder="the key column, e.g. customer_id"
                disabled={disabled}
                onSave={(text) => save({ grain: (text ?? '').split(',').map((t) => t.trim()).filter(Boolean) })}
              />
            </Row>
            <Row label="Active on">
              <TextField
                label="Cumulative date"
                value={entity.cumulative?.date ?? null}
                placeholder="entity.column whose day counts, e.g. fct_orders.ordered_at"
                disabled={disabled}
                onSave={(date) =>
                  date && save({ cumulative: { date, measures: entity.cumulative?.measures ?? {} } })
                }
              />
            </Row>
            <Row label="Each day">
              <TextField
                label="Cumulative measures"
                multiline
                value={
                  Object.entries(entity.cumulative?.measures ?? {})
                    .map(([name, sql]) => `${name} = ${sql}`)
                    .join('\n') || null
                }
                placeholder={'orders = count(*)\nspend = sum(fct_orders.amount)'}
                disabled={disabled || !entity.cumulative}
                onSave={(text) => {
                  const measures: Record<string, string> = {}
                  for (const line of (text ?? '').split('\n')) {
                    const [name, ...rest] = line.split('=')
                    if (name.trim() && rest.length) measures[name.trim()] = rest.join('=').trim()
                  }
                  save({ cumulative: { date: entity.cumulative!.date, measures } })
                }}
              />
            </Row>
            {entity.cumulative && <Backfill entity={entity} onJob={onJob} />}
          </>
        )}
        {entity.kind === 'accumulating' && (
          <>
            <Row label="Per">
              <TextField
                label="Grain"
                value={entity.grain.join(', ') || null}
                placeholder="the key of each row, e.g. order_id"
                disabled={disabled}
                onSave={(text) => save({ grain: (text ?? '').split(',').map((t) => t.trim()).filter(Boolean) })}
              />
            </Row>
            <Row label="Milestones">
              <TextField
                label="Milestones"
                value={entity.accumulating?.milestones.join(', ') || null}
                placeholder="its date columns, in order: placed_at, shipped_at, delivered_at"
                disabled={disabled}
                onSave={(text) => {
                  const milestones = (text ?? '').split(',').map((t) => t.trim()).filter(Boolean)
                  save({ accumulating: milestones.length ? { milestones, unit: entity.accumulating?.unit ?? 'day' } : null })
                }}
              />
            </Row>
            <Row label="Time in">
              <SelectField
                label="Unit of the time between milestones"
                value={entity.accumulating?.unit ?? 'day'}
                options={['day', 'hour', 'minute']}
                disabled={disabled || !entity.accumulating}
                onSave={(unit) => unit && save({ accumulating: { milestones: entity.accumulating!.milestones, unit } })}
              />
            </Row>
            <p className="muted small inspector__hint">
              One row per key, updated as it passes each milestone. A milestone once reached keeps its date, and the time
              between consecutive milestones is a column of its own.
            </p>
          </>
        )}
        {entity.kind === 'dimension' && entity.layer !== 'raw' && (
          <>
            <Row label="History">
              <SelectField
                label="History: scd1 overwrites; scd2 keeps every version; scd3 the previous value; scd4 a history table; scd6 scd2 with current values"
                value={entity.history}
                options={choices.histories}
                disabled={disabled}
                onSave={(history) => history && save({ history })}
              />
            </Row>
            {(entity.history === 'scd3' || entity.history === 'scd6') && (
              <Row label="Tracked">
                <TextField
                  label={entity.history === 'scd3' ? 'Columns that keep their previous value' : 'Columns with their current value on every version'}
                  value={entity.tracked.join(', ') || null}
                  placeholder="every column but the keys"
                  disabled={disabled}
                  onSave={(text) => save({ tracked: (text ?? '').split(',').map((c) => c.trim()).filter(Boolean) })}
                />
              </Row>
            )}
            <Row label="Unknown row">
              <SelectField
                label="Unknown member"
                value={entity.unknown_member === null ? 'as the project' : entity.unknown_member ? 'yes' : 'no'}
                options={['as the project', 'yes', 'no']}
                disabled={disabled}
                onSave={(choice) => save({ unknown_member: choice === 'yes' ? true : choice === 'no' ? false : null })}
              />
            </Row>
            <Row label="Conformed">
              <SelectField
                label="Conformed: shared by every domain"
                value={entity.conformed ? 'yes' : 'no'}
                options={['no', 'yes']}
                disabled={disabled}
                onSave={(choice) => save({ conformed: choice === 'yes' })}
              />
            </Row>
            <p className="muted small inspector__hint">
              The unknown row (key -1) is what facts point at when their key to this table is missing, so no fact row is
              lost. A conformed dimension is one table every domain's facts use, instead of a copy each.
            </p>
          </>
        )}
        {entity.layer !== 'raw' && entity.layer !== 'staging' && (
          <Row label="Access">
            <SelectField
              label="Who may build on it (dbt access)"
              value={entity.access}
              options={['private', 'protected', 'public']}
              allowEmpty
              disabled={disabled}
              onSave={(access) => save({ access })}
            />
          </Row>
        )}
        <Row label="Refreshed">
          <span className="small">
            {(state.orchestration?.schedules ?? [])
              .filter((s) => s.entities.includes(entity.name))
              .map((s) => `${s.name}: ${s.when}`)
              .join('; ') || <span className="muted">by no schedule</span>}
          </span>
        </Row>
        <Row label="Description">
          <TextField
            label="Description"
            value={entity.description}
            multiline
            disabled={disabled}
            placeholder="What one row means"
            onSave={(description) => save({ description })}
          />
        </Row>
      </section>

      {entity.layer !== 'raw' && entity.kind !== 'cumulative' && <RowsAndQuery entity={entity} run={run} disabled={disabled} />}

      <section className="section">
        <div className="section__head">
          <h3 className="section__title">
            Columns{' '}
            <span className="muted">
              {search ? `${shown.length} of ${entity.attributes.length}` : entity.attributes.length}
            </span>
          </h3>
          {editable && (
            <div className="section__actions">
              {entity.layer !== 'raw' && (
                <button
                  className="button button--small"
                  onClick={() => {
                    setCalculating(!calculating)
                    setPicking(false)
                  }}
                  aria-expanded={calculating}
                >
                  + Calculated
                </button>
              )}
              <button
                className="button button--small"
                onClick={() => {
                  setPicking(!picking)
                  setCalculating(false)
                }}
                aria-expanded={picking}
              >
                + From a source table
              </button>
            </div>
          )}
        </div>
        {picking && <CopyColumns state={state} entity={entity} run={run} onDone={() => setPicking(false)} />}
        {!picking && !calculating && entity.attributes.length === 0 && entity.layer !== 'raw' && state.editable && (
          <div className="callout">
            <span>No columns yet.</span>
            <button className="button button--small button--primary" onClick={() => setPicking(true)}>
              Pick them from its source tables
            </button>
          </div>
        )}
        {calculating && <CalculatedColumn state={state} entity={entity} run={run} onDone={() => setCalculating(false)} />}
        {entity.attributes.length > 6 && (
          <input
            className="input input--search"
            type="search"
            placeholder="Find a column"
            aria-label="Find a column"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        )}
        {state.editable && entity.attributes.length > 1 && (
          <div className="columns__select">
            {selecting ? (
              <>
                <span className="small">{selected.size} selected</span>
                <button className="link-button" onClick={() => setSelected(new Set(shown.map((a) => a.id)))}>
                  All{search.trim() ? ' shown' : ''}
                </button>
                <button className="link-button" onClick={() => setSelected(new Set())}>
                  None
                </button>
                <button
                  className="button button--small button--danger"
                  disabled={selected.size === 0 || selected.size === entity.attributes.length}
                  title={selected.size === entity.attributes.length ? 'A table keeps at least one column' : undefined}
                  onClick={async () => {
                    const names = entity.attributes.filter((a) => selected.has(a.id)).map((a) => a.name)
                    const ok = await careful(
                      run,
                      () => api.removeColumns(entity.id, [...selected]),
                      `Remove ${names.length} column${names.length === 1 ? '' : 's'} from ${entity.name}: ${names.slice(0, 6).join(', ')}${names.length > 6 ? '…' : ''}?`,
                    )
                    if (ok) {
                      setSelected(new Set())
                      setSelecting(false)
                    }
                  }}
                >
                  Delete {selected.size || ''} column{selected.size === 1 ? '' : 's'}
                </button>
                <button
                  className="link-button"
                  onClick={() => {
                    setSelecting(false)
                    setSelected(new Set())
                  }}
                >
                  Done
                </button>
              </>
            ) : (
              <button className="link-button" onClick={() => setSelecting(true)}>
                Select columns…
              </button>
            )}
          </div>
        )}
        <div className="columns">
          <div className="columns__head">
            <span />
            <span>Name</span>
            <span>Type</span>
            <span title="Primary key">PK</span>
            <span title="Not null">NN</span>
            <span />
            <span />
          </div>
          {shown.map((a) => (
            <div
              key={a.id}
              className={[
                'columns__row',
                dragging === a.id ? 'columns__row--dragging' : '',
                dropAt?.id === a.id ? (dropAt.after ? 'columns__row--drop-after' : 'columns__row--drop-before') : '',
              ].join(' ')}
              onDragOver={(e) => {
                if (!dragging || dragging === a.id) return
                e.preventDefault()
                const box = e.currentTarget.getBoundingClientRect()
                setDropAt({ id: a.id, after: e.clientY > box.top + box.height / 2 })
              }}
              onDragLeave={() => setDropAt((d) => (d?.id === a.id ? null : d))}
              onDrop={(e) => {
                e.preventDefault()
                if (dragging && dropAt) move(dragging, dropAt.id, dropAt.after)
                setDragging(null)
                setDropAt(null)
              }}
            >
              {selecting ? (
                <input
                  type="checkbox"
                  aria-label={`Select ${a.name}`}
                  checked={selected.has(a.id)}
                  onChange={() => {
                    const next = new Set(selected)
                    if (next.has(a.id)) next.delete(a.id)
                    else next.add(a.id)
                    setSelected(next)
                  }}
                />
              ) : (
              <button
                className="drag-handle"
                draggable={!disabled}
                disabled={disabled}
                title="Drag to move, or Alt+↑/↓"
                aria-label={`Move ${a.name}: Alt and arrow keys`}
                onDragStart={(e) => {
                  e.dataTransfer.effectAllowed = 'move'
                  e.dataTransfer.setData('text/plain', a.name)
                  setDragging(a.id)
                }}
                onDragEnd={() => {
                  setDragging(null)
                  setDropAt(null)
                }}
                onKeyDown={(e) => {
                  if (!e.altKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown')) return
                  e.preventDefault()
                  step(a.id, e.key === 'ArrowUp' ? -1 : 1)
                }}
              >
                ⋮⋮
              </button>
              )}
              <TextField label={`${a.name} name`} value={a.name} disabled={disabled} onSave={(name) => name && saveColumn(a.id, { name })} />
              <TextField
                label={`${a.name} type`}
                value={a.type}
                options={choices.types}
                disabled={disabled}
                onSave={(type) => type && saveColumn(a.id, { type })}
              />
              <input
                type="checkbox"
                aria-label={`${a.name} is part of the primary key`}
                checked={a.key === 'primary'}
                disabled={disabled}
                onChange={(e) => saveColumn(a.id, { key: e.target.checked ? 'primary' : null })}
              />
              <input
                type="checkbox"
                aria-label={`${a.name} is not null`}
                checked={!a.nullable}
                disabled={disabled}
                onChange={(e) => saveColumn(a.id, { nullable: !e.target.checked })}
              />
              <button
                className={
                  lineageOf?.entity === entity.name && lineageOf.column === a.name
                    ? 'icon-button lineage-button lineage-button--active'
                    : 'icon-button lineage-button'
                }
                title={`Lineage of ${a.name}: where it comes from and what uses it`}
                aria-label={`Lineage of ${a.name}`}
                aria-pressed={lineageOf?.entity === entity.name && lineageOf.column === a.name}
                onClick={() =>
                  onLineage(
                    lineageOf?.entity === entity.name && lineageOf.column === a.name
                      ? null
                      : { entity: entity.name, column: a.name },
                  )
                }
              >
                ⇄
              </button>
              <button
                className="icon-button"
                title={`Remove ${a.name}`}
                aria-label={`Remove ${a.name}`}
                disabled={disabled}
                onClick={() => careful(run, () => api.removeColumn(entity.id, a.id))}
              >
                ×
              </button>
            </div>
          ))}
          {editable && (
            <form
              className="columns__row columns__row--new"
              onSubmit={(e) => {
                e.preventDefault()
                addColumn()
              }}
            >
              <span />
              <input
                className="input"
                placeholder="new_column"
                aria-label="New column name"
                value={column.name}
                onChange={(e) => setColumn({ ...column, name: e.target.value })}
              />
              <ComboInput
                aria-label="New column type"
                value={column.type}
                options={choices.types}
                onChange={(type) => setColumn({ ...column, type })}
              />
              <button className="button button--small" type="submit" disabled={!column.name.trim()}>
                Add
              </button>
            </form>
          )}
        </div>
      </section>

      {entity.layer !== 'raw' && <Mappings state={state} entity={entity} run={run} filter={matches} />}

      <Relationships state={state} entity={entity} run={run} />

      <QualitySection entity={entity} disabled={disabled} saveEntity={save} saveColumn={saveColumn} />

      {editable && (
        <section className="section section--danger">
          <button
            className="button button--danger"
            onClick={() =>
              careful(
                run,
                () => api.removeEntity(entity.id),
                `Remove ${entity.name}, its file and the relationships that use it?`,
              )
            }
          >
            Remove entity
          </button>
        </section>
      )}
    </>
  )
}

/** How each column is derived: `entity.column` sources and an optional SQL expression (DuckDB SQL). */
/** A new column worked out by an expression: its name, its type (suggested from the expression) and the SQL. */
function CalculatedColumn({ state, entity, run, onDone }: { state: State; entity: Entity; run: Run; onDone: () => void }) {
  const [name, setName] = useState('')
  const [type, setType] = useState('')
  return (
    <ExpressionEditor
      entities={(state.model?.entities ?? []).filter((e) => e.id !== entity.id)}
      target={entity.name}
      initial=""
      saveLabel="Add column"
      onCancel={onDone}
      onSave={async (expression, check) => {
        if (!name.trim() || !expression) return false
        const ok = await run(() =>
          api.addCalculatedColumn(entity.id, { name: name.trim(), expression, type: type.trim() || check?.type || null }),
        )
        if (ok) onDone()
        return ok
      }}
    >
      <div className="expression__fields">
        <input
          className="input"
          placeholder="column_name"
          aria-label="Calculated column name"
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        <ComboInput
          placeholder="type (from the expression)"
          aria-label="Calculated column type"
          value={type}
          options={state.choices.types}
          onChange={setType}
        />
      </div>
    </ExpressionEditor>
  )
}

function Mappings({ state, entity, run, filter }: { state: State; entity: Entity; run: Run; filter: (name: string) => boolean }) {
  const disabled = !state.editable
  const [picking, setPicking] = useState<string | null>(null) // the column whose sources are being picked
  const [editing, setEditing] = useState<string | null>(null) // the column whose expression is open
  const others = (state.model?.entities ?? []).filter((e) => e.id !== entity.id)
  const mappingFor = (name: string) => entity.mappings.find((m) => m.target.toLowerCase() === name.toLowerCase())
  const save = (columnId: string, sources: string[], expression: string | null) =>
    run(() => api.setMapping(entity.id, columnId, { sources, expression }))

  return (
    <section className="section">
      <h3 className="section__title">
        Mappings <span className="muted">{entity.mappings.length} of {entity.attributes.length}</span>
      </h3>
      <p className="muted small">
        Where each column comes from: click its box to see the columns it uses, in full, and tick others. Add
        an expression in DuckDB SQL to combine or calculate; it is translated for your warehouse.
      </p>
      <div className="mappings">
        {entity.attributes.filter((a) => filter(a.name)).map((a) => {
          const mapping = mappingFor(a.name)
          const sources = mapping?.sources ?? []
          const expression = mapping?.expression ?? null
          return (
            <div key={a.id} className="mapping-block">
              <div className={mapping ? 'mapping' : 'mapping mapping--missing'}>
                <code className="mapping__target">{a.name}</code>
                <button
                  className={sources.length ? 'mapping__sources' : 'mapping__sources mapping__sources--empty'}
                  disabled={disabled && !sources.length}
                  aria-expanded={picking === a.id}
                  aria-label={`The sources of ${a.name}: ${sources.join(', ') || 'none yet'}`}
                  title={sources.join('\n') || 'Pick the columns it comes from'}
                  onClick={() => setPicking(picking === a.id ? null : a.id)}
                >
                  <code>{sources.length ? sources[0] : 'entity.column'}</code>
                  {sources.length > 1 && <span className="mapping__more">+{sources.length - 1}</span>}
                  <ChevronDown size={13} aria-hidden />
                </button>
                <button
                  className={expression ? 'expression-button' : 'expression-button expression-button--empty'}
                  disabled={disabled && !expression}
                  aria-expanded={editing === a.id}
                  aria-label={`${a.name} expression`}
                  title={expression ?? 'Add an expression to combine or calculate'}
                  onClick={() => setEditing(editing === a.id ? null : a.id)}
                >
                  <span className="expression-button__fx">ƒx</span>
                  <code>{expression ?? 'expression'}</code>
                </button>
              </div>
              {editing === a.id && !disabled && (
                <ExpressionEditor
                  entities={others}
                  target={entity.name}
                  initial={expression ?? ''}
                  sources={sources}
                  onCancel={() => setEditing(null)}
                  onSave={async (text, check) => {
                    // The columns an expression reads become the mapping's sources.
                    const next = text && check?.references.length ? check.references : sources
                    if (await save(a.id, next, text)) setEditing(null)
                  }}
                />
              )}
              {picking === a.id && (
                <ColumnPicker
                  entities={others}
                  initial={sources}
                  showTicked
                  readOnly={disabled}
                  doneLabel="Use these"
                  onCancel={() => setPicking(null)}
                  onDone={async (picked) => {
                    if (await save(a.id, picked.map((c) => `${c.entity}.${c.column}`), expression)) setPicking(null)
                  }}
                />
              )}
            </div>
          )
        })}
      </div>
    </section>
  )
}

export function RelationshipPanel({ state, relationship, run }: { state: State; relationship: Relationship; run: Run }) {
  const { choices, editable } = state
  const disabled = !editable
  const save = (changes: Record<string, unknown>) =>
    careful(run, () => api.updateRelationship(relationship.id, changes))
  const issues = state.diagnostics.filter((d) => d.where?.startsWith(`relationships[${relationship.name ?? ''}`))

  return (
    <div className="panel__body">
      <div className="panel__heading panel__heading--relationship">
        <code>{relationship.from}</code>
        <span className="arrow">→</span>
        <code>{relationship.to}</code>
      </div>
      {relationship.name && <Issues diagnostics={issues} />}

      <section className="section">
        <h3 className="section__title">Join</h3>
        <ul className="keys">
          {relationship.keys.map((k) => (
            <li key={`${k.from}=${k.to}`}>
              <code>
                {relationship.from}.{k.from}
              </code>{' '}
              = <code>{relationship.to}.{k.to}</code>
            </li>
          ))}
        </ul>
      </section>

      <section className="section">
        <Row label="Cardinality">
          <SelectField
            label="Cardinality"
            value={relationship.cardinality}
            options={choices.cardinalities}
            disabled={disabled}
            onSave={(cardinality) => save({ cardinality })}
          />
        </Row>
        <Row label="Optional">
          <input
            type="checkbox"
            aria-label="A row may have no match"
            checked={relationship.optional}
            disabled={disabled}
            onChange={(e) => save({ optional: e.target.checked })}
          />
        </Row>
        <Row label="Role">
          <TextField label="Role" value={relationship.role} disabled={disabled} placeholder="e.g. pickup" onSave={(role) => save({ role })} />
        </Row>
        <Row label="Name">
          <TextField label="Name" value={relationship.name} disabled={disabled} placeholder="optional" onSave={(name) => save({ name })} />
        </Row>
        <Row label="Description">
          <TextField label="Description" value={relationship.description} multiline disabled={disabled} onSave={(description) => save({ description })} />
        </Row>
      </section>

      {editable && (
        <section className="section section--danger">
          <button className="button button--danger" onClick={() => run(() => api.removeRelationship(relationship.id))}>
            Remove relationship
          </button>
        </section>
      )}
    </div>
  )
}

type Picked = { entity: string; column: string; type: string }

/** Columns of other tables, grouped by table, with tick boxes and a search box. */
function ColumnPicker({
  entities,
  initial,
  onDone,
  onCancel,
  doneLabel,
  suggested = 0,
  existing,
  showTicked = false,
  readOnly = false,
  staging,
}: {
  staging?: Record<string, string> // raw tables' staging views, named beside them
  entities: Entity[]
  showTicked?: boolean // list what is ticked now first, in full
  readOnly?: boolean // show the list without changing it
  suggested?: number // the first this many tables are where it most likely reads from
  existing?: Set<string> // lower-case names the table already has: shown, not tickable
  initial: string[]
  onDone: (picked: Picked[]) => void
  onCancel: () => void
  doneLabel: string
}) {
  const [ticked, setTicked] = useState<Set<string>>(() => new Set(initial.map((s) => s.toLowerCase())))
  const [search, setSearch] = useState('')
  const all = useMemo(
    () =>
      entities.flatMap((e) =>
        e.attributes.map((a) => ({ entity: e.name, column: a.name, type: a.type, key: `${e.name}.${a.name}`.toLowerCase() })),
      ),
    [entities],
  )
  const query = search.trim().toLowerCase()
  const shown = all.filter((c) => !query || c.key.includes(query))
  const groups = [...new Set(shown.map((c) => c.entity))]
  const firstOther = entities[suggested]?.name
  const has = (column: string) => existing?.has(column.toLowerCase()) ?? false
  const toggle = (keys: string[], on: boolean) => {
    const next = new Set(ticked)
    keys.forEach((k) => (on ? next.add(k) : next.delete(k)))
    setTicked(next)
  }
  return (
    <div className="picker">
      <input
        className="input input--search"
        type="search"
        autoFocus
        placeholder="Find a table or column"
        aria-label="Find a table or column"
        value={search}
        onChange={(e) => setSearch(e.target.value)}
      />
      <div className="picker__list">
        {showTicked && !query && initial.length > 0 && (
          <fieldset className="picker__group picker__group--used">
            <legend>Used now</legend>
            {initial.map((ref) => {
              const key = ref.toLowerCase()
              const found = all.find((c) => c.key === key)
              return (
                <label key={key} className="picker__item">
                  <input
                    type="checkbox"
                    aria-label={`${ref} (used now)`}
                    checked={ticked.has(key)}
                    disabled={readOnly}
                    onChange={(e) => toggle([key], e.target.checked)}
                  />
                  <code className="picker__full">{found ? `${found.entity}.${found.column}` : ref}</code>
                  <span className="muted">{found?.type ?? 'not found'}</span>
                </label>
              )
            })}
          </fieldset>
        )}
        {groups.length === 0 && <p className="muted small">No columns match.</p>}
        {groups.map((group) => {
          const columns = shown.filter((c) => c.entity === group)
          const open = columns.filter((c) => !has(c.column))
          const allOn = open.length > 0 && open.every((c) => ticked.has(c.key))
          const heading =
            suggested > 0 && group === entities[0]?.name
              ? 'Where it most likely reads from'
              : suggested > 0 && group === firstOther
                ? 'Other tables'
                : null
          return (
            <div key={group}>
              {heading && !query && <p className="picker__heading">{heading}</p>}
              <fieldset className="picker__group">
              <legend>
                <label>
                  <input
                    type="checkbox"
                    aria-label={`All columns of ${group}`}
                    checked={allOn}
                    disabled={open.length === 0}
                    onChange={(e) => toggle(open.map((c) => c.key), e.target.checked)}
                  />
                  <code>{group}</code>
                  {staging?.[group] && <span className="muted small"> read as {staging[group]}</span>}
                </label>
              </legend>
              {columns.map((c) => (
                <label key={c.key} className={has(c.column) ? 'picker__item picker__item--have' : 'picker__item'}>
                  <input
                    type="checkbox"
                    aria-label={`${c.entity}.${c.column}`}
                    checked={has(c.column) || ticked.has(c.key)}
                    disabled={has(c.column) || readOnly}
                    onChange={(e) => toggle([c.key], e.target.checked)}
                  />
                  <span>{c.column}</span>
                  <span className="muted">{has(c.column) ? 'already here' : c.type}</span>
                </label>
              ))}
              </fieldset>
            </div>
          )
        })}
      </div>
      <div className="picker__actions">
        <span className="muted small">{ticked.size} ticked</span>
        <button className="button button--small" onClick={onCancel}>
          Cancel
        </button>
        <button
          className="button button--primary button--small"
          disabled={readOnly}
          onClick={() => onDone(all.filter((c) => ticked.has(c.key)).map(({ entity, column, type }) => ({ entity, column, type })))}
        >
          {doneLabel}
        </button>
      </div>
    </div>
  )
}

const LAYER_ORDER = ['raw', 'staging', 'intermediate', 'marts', 'semantic']

/** The tables a table most likely reads from: those its mappings and relationships already name,
 * the one whose name it carries (stg_nyc_tlc__yellow_tripdata reads yellow_tripdata), then tables
 * in the layers before it. */
export function likelySources(entity: Entity, entities: Entity[], relationships: Relationship[]): Entity[] {
  const others = entities.filter((e) => e.id !== entity.id)
  const named = new Set(
    entity.mappings.flatMap((m) => m.sources.map((ref) => ref.split('.')[0].toLowerCase())),
  )
  for (const r of relationships) if (r.from.toLowerCase() === entity.name.toLowerCase()) named.add(r.to.toLowerCase())
  const lower = entity.name.toLowerCase()
  const score = (e: Entity) => {
    if (named.has(e.name.toLowerCase())) return 0
    if (lower.includes(e.name.toLowerCase())) return 1
    if (LAYER_ORDER.indexOf(e.layer) === LAYER_ORDER.indexOf(entity.layer) - 1) return 2
    return 9
  }
  return others.filter((e) => score(e) < 9).sort((a, b) => score(a) - score(b))
}

/** Add columns copied from other tables: same names and types, mapped to where they come from. */
function CopyColumns({ state, entity, run, onDone }: { state: State; entity: Entity; run: Run; onDone: () => void }) {
  const entities = state.model?.entities ?? []
  const suggested = likelySources(entity, entities, state.model?.relationships ?? [])
  const rest = entities.filter((e) => e.id !== entity.id && !suggested.includes(e))
  const existing = new Set(entity.attributes.map((a) => a.name.toLowerCase()))
  const add = async (picked: Picked[]) => {
    const fresh = picked.filter((c) => !existing.has(c.column.toLowerCase()))
    if (fresh.length === 0) return onDone()
    if (await run(() => api.copyColumns(entity.id, fresh.map((c) => `${c.entity}.${c.column}`)))) onDone()
  }
  return (
    <div className="copy-columns">
      <p className="muted small">
        Tick the columns to bring into <code>{entity.name}</code>. They keep their names, types and descriptions
        {entity.layer !== 'raw' ? ', and are mapped to where they come from' : ''}. Untick what you do not need.
        {entity.layer !== 'raw' && ' A raw table’s columns are read from its staging view, cleaned and typed.'}
      </p>
      <ColumnPicker
        staging={entity.layer !== 'raw' ? state.staging : undefined}
        entities={[...suggested, ...rest]}
        suggested={suggested.length}
        existing={existing}
        initial={[]}
        doneLabel="Add columns"
        onCancel={onDone}
        onDone={add}
      />
    </div>
  )
}

/** The relationships this entity takes part in, and a form to add one without dragging. */
function Relationships({ state, entity, run }: { state: State; entity: Entity; run: Run }) {
  const relationships = (state.model?.relationships ?? []).filter(
    (r) => r.from.toLowerCase() === entity.name.toLowerCase() || r.to.toLowerCase() === entity.name.toLowerCase(),
  )
  const others = (state.model?.entities ?? []).filter((e) => e.id !== entity.id)
  const [adding, setAdding] = useState(false)
  const [suggesting, setSuggesting] = useState(false)
  const [draft, setDraft] = useState({ column: '', to: '', toColumn: '', cardinality: 'many_to_one' })
  const target = others.find((e) => e.name === draft.to)
  const valid = draft.column && target && draft.toColumn

  const add = async () => {
    if (!valid) return
    const ok = await run(() =>
      api.addRelationship({
        from: entity.name,
        to: draft.to,
        keys: [{ from: draft.column, to: draft.toColumn }],
        cardinality: draft.cardinality,
      }),
    )
    if (ok) {
      setAdding(false)
      setDraft({ column: '', to: '', toColumn: '', cardinality: 'many_to_one' })
    }
  }

  return (
    <section className="section">
      <div className="section__head">
        <h3 className="section__title">
          Relationships <span className="muted">{relationships.length}</span>
        </h3>
        {!adding && (
          <span className="section__buttons">
            <button className="button button--small" title="Relationships the source defines or the names suggest, checked on the data" onClick={() => setSuggesting(true)}>
              Suggestions
            </button>
            {state.editable && (
              <button className="button button--small" onClick={() => setAdding(true)}>
                + Relationship
              </button>
            )}
          </span>
        )}
      </div>
      {suggesting && <SuggestedRelationships state={state} entity={entity.name} run={run} onClose={() => setSuggesting(false)} />}
      {relationships.length > 0 && (
        <ul className="keys">
          {relationships.map((r) => (
            <li key={r.id}>
              <code>
                {r.from}.{r.keys.map((k) => k.from).join(', ')}
              </code>{' '}
              → <code>{r.to}.{r.keys.map((k) => k.to).join(', ')}</code>
              <span className="muted"> {r.role ? `· ${r.role}` : ''}</span>
            </li>
          ))}
        </ul>
      )}
      {adding && (
        <form
          className="relationship-form"
          onSubmit={(e) => {
            e.preventDefault()
            add()
          }}
        >
          <Row label="Points to table">
            <select
              className="input"
              autoFocus
              value={draft.to}
              onChange={(e) =>
                setDraft({ ...draft, to: e.target.value, toColumn: primaryKey(others.find((o) => o.name === e.target.value)) })
              }
            >
              <option value="">—</option>
              {others.map((e) => (
                <option key={e.id}>{e.name}</option>
              ))}
            </select>
          </Row>
          <Row label="This column">
            <ColumnSearch
              label="This table's column that points"
              entity={entity}
              value={draft.column}
              near={draft.to}
              onChange={(name) => setDraft({ ...draft, column: name })}
            />
          </Row>
          <Row label="Points at">
            <ColumnSearch
              label="The column it points at"
              entity={target}
              value={draft.toColumn}
              near={draft.column}
              onChange={(name) => setDraft({ ...draft, toColumn: name })}
            />
          </Row>
          <Row label="Cardinality">
            <select
              className="input"
              value={draft.cardinality}
              onChange={(e) => setDraft({ ...draft, cardinality: e.target.value })}
            >
              {state.choices.cardinalities.map((c) => (
                <option key={c}>{c}</option>
              ))}
            </select>
          </Row>
          <div className="dialog__actions">
            <button type="button" className="button button--small" onClick={() => setAdding(false)}>
              Cancel
            </button>
            <button type="submit" className="button button--primary button--small" disabled={!valid}>
              Add relationship
            </button>
          </div>
        </form>
      )}
    </section>
  )
}

/** Fill a cumulative table for a range of days, one day after another, as its daily runs would have. */
function Backfill({ entity, onJob }: { entity: Entity; onJob: (kind: string, options: Record<string, unknown>) => void }) {
  const [range, setRange] = useState({ from: '', to: '' })
  const ok = range.from && range.to && range.from <= range.to
  return (
    <Row label="Backfill">
      <div className="backfill">
        <input className="input" type="date" aria-label="First day" value={range.from} onChange={(e) => setRange({ ...range, from: e.target.value })} />
        <span className="muted">to</span>
        <input className="input" type="date" aria-label="Last day" value={range.to} onChange={(e) => setRange({ ...range, to: e.target.value })} />
        <button
          className="button button--small"
          disabled={!ok}
          title={ok ? `murakumo backfill ${entity.name} --from ${range.from} --to ${range.to}` : 'Choose the first and last day'}
          onClick={() => onJob('backfill', { table: entity.name, from: range.from, to: range.to })}
        >
          Backfill
        </button>
      </div>
    </Row>
  )
}
