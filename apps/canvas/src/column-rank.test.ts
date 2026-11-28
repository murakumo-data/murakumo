import { describe, expect, it } from 'vitest'

import type { Entity } from './api'
import { primaryKey, rankedColumns } from './column-rank'

const table = (name: string, columns: [string, string?][]) =>
  ({ name, attributes: columns.map(([n, key], i) => ({ id: String(i), name: n, key: key ?? null })) }) as unknown as Entity

describe('column ranking', () => {
  const loans = table('vrp_mortgageloans', [
    ['vrp_name'],
    ['vrp_amount'],
    ['vrp_contactid_value'],
    ['owninguser_value'],
    ['vrp_mortgageloanid', 'primary'],
  ])

  it('lists the key first, then what names the other table, then other ids', () => {
    expect(rankedColumns(loans, 'contacts')).toEqual([
      'vrp_mortgageloanid',
      'vrp_contactid_value',
      'owninguser_value',
      'vrp_name',
      'vrp_amount',
    ])
  })

  it('keeps the table order when nothing is near', () => {
    expect(rankedColumns(loans).slice(0, 3)).toEqual(['vrp_mortgageloanid', 'vrp_contactid_value', 'owninguser_value'])
    expect(rankedColumns(undefined)).toEqual([])
  })

  it('finds the key to point at', () => {
    expect(primaryKey(loans)).toBe('vrp_mortgageloanid')
    expect(primaryKey(table('notes', [['body']]))).toBe('')
  })
})
