import type { Entity } from './api'

// Which of a table's columns a relationship most likely uses, so a wide table's are found quickly.

const stem = (name: string) =>
  name
    .toLowerCase()
    .replace(/^_+|_+$/g, '')
    .replace(/_value$|_id$|id$|_key$|key$/, '')
    .replace(/ies$/, 'y')
    .replace(/s$/, '')

/** The columns of a table, likeliest first for a relationship with `near` (a table or column name). */
export function rankedColumns(entity: Entity | undefined, near?: string): string[] {
  if (!entity) return []
  const hint = near ? stem(near.split('.').pop() ?? near) : ''
  const score = (name: string, key: string | null | undefined) => {
    const lower = name.toLowerCase()
    if (key === 'primary') return 0
    if (hint.length > 2 && lower.includes(hint)) return 1
    if (/(_value|_id|id|_key)$/.test(lower)) return 2
    return 3
  }
  return entity.attributes
    .map((a, i) => ({ name: a.name, rank: score(a.name, a.key), i }))
    .sort((a, b) => a.rank - b.rank || a.i - b.i)
    .map((c) => c.name)
}

export function primaryKey(entity: Entity | undefined): string {
  return entity?.attributes.find((a) => a.key === 'primary')?.name ?? ''
}
