import { useEffect, useState } from 'react'

import type { Entity } from './api'
import { rankedColumns } from './column-rank'
import { ComboInput } from './Field'

// Choosing a column of a wide table (a Dynamics table has hundreds) by typing part of its name.
// The likely ones come first: the table's key, then those that name the other table, then ids.

/** A box to type part of a column's name in; the matching columns show under it. Only a column the
 * table has is chosen: anything else typed leaves the choice empty. */
export function ColumnSearch({
  entity,
  value,
  onChange,
  near,
  autoFocus,
  label,
}: {
  entity: Entity | undefined
  value: string
  onChange: (column: string) => void
  near?: string // the other end, to list the likeliest columns first
  autoFocus?: boolean
  label: string
}) {
  const [text, setText] = useState(value)
  // Follow a column chosen from outside (the key filled in when the table is chosen), or a new
  // table; not an empty choice, which only means what is typed is not a column yet.
  useEffect(() => {
    if (value) setText(value)
  }, [value])
  useEffect(() => setText(value), [entity?.name]) // eslint-disable-line react-hooks/exhaustive-deps
  const options = rankedColumns(entity, near)
  const exact = (typed: string) => entity?.attributes.find((a) => a.name.toLowerCase() === typed.trim().toLowerCase())?.name ?? ''
  const typed = text.trim()
  const matches = typed ? options.filter((o) => o.toLowerCase().includes(typed.toLowerCase())).length : options.length
  return (
    <span className="column-search">
      <ComboInput
        value={text}
        options={options}
        disabled={!entity}
        aria-label={label}
        autoFocus={autoFocus}
        placeholder={entity ? `Type to search ${entity.attributes.length} columns` : 'Choose the table first'}
        onChange={(next) => {
          setText(next)
          onChange(exact(next))
        }}
        onPick={(picked) => {
          setText(picked)
          onChange(picked)
        }}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && !exact(text)) e.preventDefault() // not a column yet: do not submit
        }}
      />
      {entity && typed && !exact(typed) && (
        <span className="muted small column-search__hint">
          {matches ? `${matches} column${matches === 1 ? '' : 's'} match: choose one` : `${entity.name} has no column like “${typed}”`}
        </span>
      )}
    </span>
  )
}
