import type { CanvasSettings, Entity, Layer, Position, Relationship } from './api'
import type { End } from './Relationship'

const LAYERS: Layer[] = ['raw', 'staging', 'intermediate', 'marts', 'semantic']
const COLUMN_WIDTH = 340
const GAP = 40

/** Each column has a handle on both sides: `in` on the left, `out` on the right. */
export const handleId = (columnId: string, side: 'in' | 'out') => `${columnId}:${side}`

/** How much of each table shows: every column, only keys, only the name, or its description. */
export type ViewMode = 'all' | 'keys' | 'names' | 'descriptions'

export const VIEW_MODES: { id: ViewMode; label: string }[] = [
  { id: 'all', label: 'All columns' },
  { id: 'keys', label: 'Keys only' },
  { id: 'names', label: 'Table names only' },
  { id: 'descriptions', label: 'Descriptions' },
]

/** Whether a table is collapsed: as set on it, or by default when it has more columns than the limit. */
export function isCollapsed(entity: Entity, canvas: CanvasSettings): boolean {
  const set = canvas.collapsed?.[entity.id]
  if (set !== undefined) return set
  return Boolean(canvas.collapse_over) && entity.attributes.length > canvas.collapse_over!
}

/** The columns a table shows: every one, or none when collapsed; its keys (PK and FK) in keys mode,
 * collapsed or not, since a wide table's keys are what that view is for; none when names-only. */
export function visibleColumns(
  entity: Entity,
  view: ViewMode,
  collapsed: boolean,
  foreignKeys: Set<string>,
  shown?: string | null, // a column to show however the table is drawn (one being pointed out)
) {
  if (view === 'names' || view === 'descriptions') return []
  const isKey = (a: Entity['attributes'][number]) => a.key === 'primary' || foreignKeys.has(a.name.toLowerCase())
  return entity.attributes.filter((a) => a.id === shown || (view === 'keys' ? isKey(a) : !collapsed))
}

export function nodeHeight(entity: Entity, shown = entity.attributes.length): number {
  return 46 + Math.max(shown, 1) * 22 + 10
}

/**
 * Where to draw entities that have no saved position. Left to right: raw tables (a group per
 * source), then staging, intermediate, marts and semantic. Inside a group, a table sits to the left
 * of the tables it points at, so relationships read left to right: lineitem, orders, customer,
 * nation, region. Saved positions are kept; new entities go below whatever is in their column.
 */
export function placeEntities(
  entities: Entity[],
  relationships: Relationship[],
  saved: Record<string, Position>,
  anchor?: Position, // where new tables go when others are already placed: the top-left of what shows
): Record<string, Position> {
  if (anchor && entities.some((e) => saved[e.id])) {
    const placed: Record<string, Position> = {}
    for (const e of entities) if (saved[e.id]) placed[e.id] = saved[e.id]
    const added = entities.filter((e) => !saved[e.id])
    return added.length ? { ...placed, ...placeTogether(added, relationships, entities, placed, anchor) } : placed
  }
  return placeAll(entities, relationships, saved)
}

const BLOCK_HEIGHT = 1100 // a column of new tables wraps into another past this
const SPACE = 120 // between new tables and the ones already there

/**
 * Tables added to a canvas that already has some (an import, say): laid out together as one
 * compact block, the same way round as a first layout, and put where the person is looking if
 * nothing is there, or else just right of everything, so they never land out of sight below it.
 */
function placeTogether(
  added: Entity[],
  relationships: Relationship[],
  all: Entity[],
  placed: Record<string, Position>,
  anchor: Position,
): Record<string, Position> {
  // Columns as a first layout would make them, each wrapped when it gets too tall.
  const columns = placeAll(added, relationships, {})
  const byColumn = new Map<number, Entity[]>()
  for (const e of added) {
    const x = columns[e.id].x
    byColumn.set(x, [...(byColumn.get(x) ?? []), e])
  }
  const tall = added.reduce((sum, e) => sum + nodeHeight(e) + GAP, 0)
  const limit = Math.max(BLOCK_HEIGHT, Math.sqrt(tall * COLUMN_WIDTH))
  const relative: Record<string, Position> = {}
  let x = 0
  let height = 0
  for (const column of [...byColumn.keys()].sort((a, b) => a - b)) {
    let y = 0
    for (const e of byColumn.get(column)!) {
      if (y > 0 && y + nodeHeight(e) > limit) {
        x += COLUMN_WIDTH
        y = 0
      }
      relative[e.id] = { x, y }
      y += nodeHeight(e) + GAP
      height = Math.max(height, y)
    }
    x += COLUMN_WIDTH
  }
  const width = x

  const sizes = new Map(all.map((e) => [e.id, e]))
  const boxes = Object.entries(placed).map(([id, p]) => ({
    left: p.x,
    top: p.y,
    right: p.x + COLUMN_WIDTH - GAP,
    bottom: p.y + nodeHeight(sizes.get(id)!),
  }))
  const free = (left: number, top: number) =>
    !boxes.some((b) => b.left < left + width && b.right > left && b.top < top + height && b.bottom > top)
  let at = { x: Math.round(anchor.x), y: Math.round(anchor.y) }
  if (!free(at.x, at.y)) {
    at = { x: Math.max(...boxes.map((b) => b.right)) + SPACE, y: Math.min(...boxes.map((b) => b.top)) }
  }
  return Object.fromEntries(Object.entries(relative).map(([id, p]) => [id, { x: at.x + p.x, y: at.y + p.y }]))
}

function placeAll(
  entities: Entity[],
  relationships: Relationship[],
  saved: Record<string, Position>,
): Record<string, Position> {
  const groupOf = (entity: Entity) => (entity.layer === 'raw' ? `raw:${entity.source ?? ''}` : entity.layer)
  const layerOrder = (group: string) => LAYERS.indexOf(group.startsWith('raw:') ? 'raw' : (group as Layer))
  const byName = new Map(entities.map((e) => [e.name.toLowerCase(), e]))

  // Depth inside the group: 0 for a table nothing in its group points past, +1 per hop.
  const parents = new Map<string, Entity[]>()
  for (const r of relationships) {
    const from = byName.get(r.from.toLowerCase())
    const to = byName.get(r.to.toLowerCase())
    if (from && to && from !== to && groupOf(from) === groupOf(to)) {
      parents.set(from.id, [...(parents.get(from.id) ?? []), to])
    }
  }
  const depth = new Map<string, number>()
  const depthOf = (entity: Entity, seen: Set<string>): number => {
    if (depth.has(entity.id)) return depth.get(entity.id)!
    if (seen.has(entity.id)) return 0 // a cycle: stop
    seen.add(entity.id)
    const value = Math.max(-1, ...(parents.get(entity.id) ?? []).map((p) => depthOf(p, seen))) + 1
    depth.set(entity.id, value)
    return value
  }
  entities.forEach((e) => depthOf(e, new Set()))

  // Columns: each group spans as many columns as its deepest chain.
  const groups = [...new Set(entities.map(groupOf))].sort((a, b) => layerOrder(a) - layerOrder(b))
  const width = new Map(groups.map((g) => [g, 0]))
  for (const e of entities) width.set(groupOf(e), Math.max(width.get(groupOf(e))!, depth.get(e.id)!))
  const start = new Map<string, number>()
  let next = 0
  for (const g of groups) {
    start.set(g, next)
    next += width.get(g)! + 1
  }
  const columnOf = (e: Entity) => start.get(groupOf(e))! + width.get(groupOf(e))! - depth.get(e.id)!

  const positions: Record<string, Position> = {}
  const bottom: Record<number, number> = {}
  for (const entity of entities) {
    const position = saved[entity.id]
    if (!position) continue
    positions[entity.id] = position
    const column = columnOf(entity)
    bottom[column] = Math.max(bottom[column] ?? 0, position.y + nodeHeight(entity) + GAP)
  }
  for (const entity of entities) {
    if (positions[entity.id]) continue
    const column = columnOf(entity)
    const y = bottom[column] ?? 0
    positions[entity.id] = { x: column * COLUMN_WIDTH, y }
    bottom[column] = y + nodeHeight(entity) + GAP
  }
  return positions
}

/** The symbols at each end, from the relationship's cardinality and whether a match is optional. */
export function ends(cardinality: string, optional: boolean): { fromEnd: End; toEnd: End } {
  const [from, to] = (
    {
      many_to_one: ['many', 'one'],
      one_to_many: ['one', 'many'],
      one_to_one: ['one', 'one'],
      many_to_many: ['many', 'many'],
    } as Record<string, [string, string]>
  )[cardinality] ?? ['many', 'one']
  // Optional: a row at the `from` end may have no match at the `to` end.
  const toEnd = (optional ? `zero-${to}` : to) as End
  return { fromEnd: from as End, toEnd }
}

// Domains get a colour each, in the order murakumo.yaml lists them. Semi-transparent, so the same
// colours read on light and dark backgrounds.
const DOMAIN_HUES = [212, 152, 32, 280, 350, 190, 80, 250]

export function domainColour(domains: string[], name: string | null, alpha = 1): string | undefined {
  if (!name) return undefined
  const index = domains.findIndex((d) => d.toLowerCase() === name.toLowerCase())
  if (index < 0) return undefined
  return `hsl(${DOMAIN_HUES[index % DOMAIN_HUES.length]} 65% 50% / ${alpha})`
}
