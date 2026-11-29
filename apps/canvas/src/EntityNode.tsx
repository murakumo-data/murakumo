import { Handle, Position, type Node, type NodeProps } from '@xyflow/react'
import { ChevronDown, ChevronRight, KeyRound, Link2 } from 'lucide-react'
import type { CSSProperties } from 'react'

import type { Entity } from './api'
import { handleId, visibleColumns, type ViewMode } from './layout'

export type EntityData = {
  entity: Entity
  foreignKeys: Set<string> // lower-case column names that hold a foreign key
  errors: number
  warnings: number
  view: ViewMode
  collapsed: boolean
  onToggleCollapsed?: (entity: Entity) => void // absent when the canvas is read-only
  labelColour?: string // the table's colour label, over its layer's colour
  labelName?: string
  stagingName?: string // a raw table's staging view
  addedColumns?: string[] // the columns Murakumo adds to it itself
  linked?: Set<string> // column ids joined by the selected or hovered relationship
  domainColour?: string // when the canvas shows domains
  lineage?: Map<string, 'focus' | 'up' | 'down'> // column ids in the lineage being shown
  faded?: boolean // not part of the lineage being shown
  columnIssues?: Map<string, { level: 'error' | 'warning'; text: string }> // by column id
  flash?: string | null // a column to point out: jumped to from a problem or a search
  picked?: string | null // the column clicked, shown in the inspector
}

export type EntityNodeType = Node<EntityData, 'entity'>

/** The handles relationships use when the column they join is not shown (collapsed, or keys only). */
export const tableHandle = (entityId: string, side: 'in' | 'out') => `${entityId}:table:${side}`

export function EntityNode({ data, selected }: NodeProps<EntityNodeType>) {
  const { entity, foreignKeys, errors, warnings, linked, domainColour, lineage, faded, view, collapsed } = data
  const columns = visibleColumns(entity, view, collapsed, foreignKeys, data.flash)
  const hiddenCount = entity.attributes.length - columns.length
  // Collapsing matters only with every column shown: keys only shows a table's keys either way.
  const canToggle = data.onToggleCollapsed && view === 'all'
  const style: CSSProperties = {}
  if (domainColour) style.boxShadow = `0 0 0 3px ${domainColour}`
  if (data.labelColour) (style as Record<string, string>)['--layer'] = data.labelColour
  return (
    <div
      className={`entity entity--${entity.layer}${selected ? ' entity--selected' : ''}${faded ? ' entity--faded' : ''}`}
      style={style}
    >
      <Handle type="target" position={Position.Left} id={tableHandle(entity.id, 'in')} className="entity__table-handle" />
      <Handle type="source" position={Position.Right} id={tableHandle(entity.id, 'out')} className="entity__table-handle" />
      <div className="entity__header">
        <div className="entity__title">
          {canToggle && (
            <button
              className="entity__toggle nodrag"
              aria-label={collapsed ? `Show the columns of ${entity.name}` : `Collapse ${entity.name}`}
              title={collapsed ? 'Show the columns' : 'Collapse'}
              onClick={(e) => {
                e.stopPropagation()
                data.onToggleCollapsed!(entity)
              }}
            >
              {collapsed ? <ChevronRight size={13} /> : <ChevronDown size={13} />}
            </button>
          )}
          <span className="entity__name">{entity.name}</span>
          {errors > 0 && <span className="badge badge--error">{errors}</span>}
          {errors === 0 && warnings > 0 && <span className="badge badge--warning">{warnings}</span>}
        </div>
        <div
          className="entity__meta"
          title={data.stagingName ? `Loaded as raw, read by everything after it as the staging view ${data.stagingName}` : undefined}
        >
          {entity.layer === 'raw' && data.stagingName ? 'raw → staging' : entity.layer}
          {entity.kind !== 'table' && ` · ${entity.kind}`}
          {entity.source && ` · ${entity.source}`}
          {entity.domain && ` · ${entity.domain}`}
          {data.labelName && ` · ${data.labelName}`}
        </div>
      </div>
      {view === 'descriptions' && (
        <p className={entity.description ? 'entity__description' : 'entity__description entity__description--none'}>
          {entity.description || 'No description yet.'}
        </p>
      )}
      {columns.length > 0 && (
        <ul className="entity__columns">
          {columns.map((column) => {
            const fk = foreignKeys.has(column.name.toLowerCase())
            const pk = column.key === 'primary'
            const issue = data.columnIssues?.get(column.id)
            const expression = entity.mappings.find((m) => m.target.toLowerCase() === column.name.toLowerCase())?.expression
            return (
              <li
                key={column.id}
                data-column={column.id}
                title={issue?.text ?? 'Click for its details'}
                className={[
                  'entity__column',
                  issue ? `entity__column--${issue.level}` : '',
                  data.flash === column.id ? 'entity__column--flash' : '',
                  data.picked === column.id ? 'entity__column--picked' : '',
                  linked?.has(column.id) ? 'entity__column--linked' : '',
                  lineage?.has(column.id) ? `entity__column--lineage entity__column--${lineage.get(column.id)}` : '',
                  lineage && !lineage.has(column.id) ? 'entity__column--faded' : '',
                ].join(' ')}
              >
                <Handle type="target" position={Position.Left} id={handleId(column.id, 'in')} />
                <span
                  className={pk ? 'entity__key entity__key--primary' : fk ? 'entity__key entity__key--foreign' : 'entity__key'}
                  title={pk ? 'Primary key' : fk ? 'Foreign key' : undefined}
                >
                  {pk ? <KeyRound size={12} aria-label="PK" /> : fk ? <Link2 size={12} aria-label="FK" /> : null}
                </span>
                <span className={pk ? 'entity__column-name entity__column-name--key' : 'entity__column-name'}>
                  {column.name}
                  {!column.nullable && !pk && <span className="entity__required" title="not null">*</span>}
                  {expression && (
                    <span className="entity__calc" title={`Calculated: ${expression}`} aria-label="calculated">
                      ƒ
                    </span>
                  )}
                  {column.from_json && (
                    <span
                      className="entity__calc"
                      title={`Unpacked in staging from ${column.from_json.column}: ${column.from_json.path.join(' › ')}`}
                      aria-label={`unpacked from ${column.from_json.column}`}
                    >
                      {'{}'}
                    </span>
                  )}
                </span>
                <span className="entity__type">
                  {issue && <span className={`entity__issue entity__issue--${issue.level}`} aria-label={issue.text} />}
                  {column.type}
                </span>
                <Handle type="source" position={Position.Right} id={handleId(column.id, 'out')} />
              </li>
            )
          })}
        </ul>
      )}
      {view === 'all' && data.addedColumns && data.addedColumns.length > 0 && columns.length > 0 && (
        <p
          className="entity__added"
          title={
            entity.layer === 'raw'
              ? 'Added by Murakumo: when each row was loaded and by which run; its staging view adds which source it came from and a hash of its values.'
              : 'Added by Murakumo: when its source row was loaded, and when this row was built. Rename them with conventions.audit_names.'
          }
        >
          + {data.addedColumns.join(', ')}
        </p>
      )}
      {entity.attributes.length === 0 && view !== 'names' && view !== 'descriptions' && (
        <p className="entity__empty">No columns yet</p>
      )}
      {hiddenCount > 0 && view !== 'names' && view !== 'descriptions' && (
        <button
          className="entity__more nodrag"
          disabled={!canToggle || !collapsed}
          onClick={(e) => {
            e.stopPropagation()
            if (collapsed) data.onToggleCollapsed?.(entity)
          }}
        >
          +{hiddenCount} column{hiddenCount === 1 ? '' : 's'}
        </button>
      )}
    </div>
  )
}
