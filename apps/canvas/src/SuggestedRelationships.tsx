import { ArrowRight, Check, X } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'

import { api, type State, type SuggestedRelationship, type Suggestions } from './api'

type Run = (action: () => Promise<State>) => Promise<boolean>

// Relationships the model is missing, each with its proof: where it came from (Dynamics' own
// definition, or names that mean the same id) and what the loaded data says. Confirmed ones can be
// added all at once; the rest are there to look at, add one by one, or set aside for good.

const message = (e: unknown) => (e instanceof Error ? e.message : String(e))

export function SuggestedRelationships({
  state,
  entity,
  run,
  onClose,
}: {
  state: State
  entity?: string // the table it was opened from: its suggestions only, unless widened
  run: Run
  onClose: () => void
}) {
  const [only, setOnly] = useState(Boolean(entity))
  const [found, setFound] = useState<Suggestions | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => {
    setFound(null)
    setError(null)
    api.suggestedRelationships(only ? entity : undefined).then(setFound, (e) => setError(message(e)))
  }, [only, entity])
  useEffect(load, [load])

  const add = async (items: SuggestedRelationship[]) => {
    setBusy(true)
    const ok = await run(() => api.addSuggested(items))
    setBusy(false)
    if (ok) load()
  }
  const dismiss = async (item: SuggestedRelationship) => {
    const dismissed = [...(state.canvas.dismissed ?? []), item.key]
    const ok = await run(() =>
      api.saveCanvas({ dismissed, label: `set aside ${item.from_entity}.${item.from_column} → ${item.to_entity}` }),
    )
    if (ok) setFound((f) => f && { ...f, suggestions: f.suggestions.filter((s) => s.key !== item.key) })
  }

  const list = found?.suggestions ?? []
  const confirmed = list.filter((s) => s.status === 'confirmed')
  const unconfirmed = list.filter((s) => s.status === 'unconfirmed')
  const unchecked = list.filter((s) => s.status === 'unchecked')
  const row = (s: SuggestedRelationship) => (
    <li key={s.key} className={`suggested suggested--${s.status}`}>
      <div className="suggested__pair">
        <code>
          {s.from_entity}.{s.from_column}
        </code>
        <ArrowRight size={13} />
        <code>
          {s.to_entity}.{s.to_column}
        </code>
        <span className={`badge ${s.source === 'dynamics' ? 'badge--source' : 'badge--quiet'}`}>
          {s.source === 'dynamics' ? 'Dynamics' : 'names'}
        </span>
      </div>
      <p className="small suggested__why">
        {s.why}. {s.reason}
        {s.filled !== null && s.filled < 1 && ` ${Math.round(s.filled * 100)}% of sampled rows have a value.`}
      </p>
      {state.editable && (
        <div className="suggested__actions">
          <button className={`button button--small${s.status === 'confirmed' ? ' button--primary' : ''}`} disabled={busy} onClick={() => add([s])}>
            Add
          </button>
          <button className="button button--small" disabled={busy} onClick={() => dismiss(s)} title="Not suggested again, for anyone">
            <X size={12} /> Set aside
          </button>
        </div>
      )}
    </li>
  )

  return (
    <div className="dialog-backdrop" onClick={onClose}>
      <div className="dialog dialog--wide suggestions" role="dialog" aria-label="Suggested relationships" onClick={(e) => e.stopPropagation()}>
        <h2>Suggested relationships</h2>
        <p className="muted small">
          From what the source defines (Dynamics) and from column names, each checked against the loaded data.{' '}
          {found?.rule}
        </p>
        {entity && (
          <label className="row suggestions__only">
            <input type="checkbox" checked={only} onChange={(e) => setOnly(e.target.checked)} /> Only those to or from <code>{entity}</code>
          </label>
        )}
        {error && <p className="stack__problem stack__problem--error">{error}</p>}
        {!found && !error && <p className="muted small">Looking, and checking each against the loaded data…</p>}
        {found?.problems.map((p) => (
          <p key={p} className="stack__problem stack__problem--warning">
            {p}
          </p>
        ))}
        {found && list.length === 0 && (
          <p className="muted small">
            <Check size={13} /> Nothing to suggest: every relationship found is already on the canvas
            {found.dismissed ? `, or was set aside (${found.dismissed})` : ''}.
          </p>
        )}
        {confirmed.length > 0 && (
          <section>
            <div className="section__head">
              <h3 className="section__title">
                Confirmed <span className="muted">{confirmed.length}</span>
              </h3>
              {state.editable && confirmed.length > 1 && (
                <button className="button button--primary button--small" disabled={busy} onClick={() => add(confirmed)}>
                  Add all {confirmed.length}
                </button>
              )}
            </div>
            <ul className="suggested__list">{confirmed.map(row)}</ul>
          </section>
        )}
        {unconfirmed.length > 0 && (
          <details open={confirmed.length === 0}>
            <summary className="section__title">
              Not confirmed <span className="muted">{unconfirmed.length}</span>
            </summary>
            <p className="muted small">The data does not bear these out yet. Add one only if you know it is right.</p>
            <ul className="suggested__list">{unconfirmed.map(row)}</ul>
          </details>
        )}
        {unchecked.length > 0 && (
          <details open={confirmed.length === 0 && unconfirmed.length === 0}>
            <summary className="section__title">
              Not checked yet <span className="muted">{unchecked.length}</span>
            </summary>
            <p className="muted small">Load the tables (Fetch and load) to check these against the data.</p>
            <ul className="suggested__list">{unchecked.map(row)}</ul>
          </details>
        )}
        <div className="dialog__actions">
          <button className="button" onClick={onClose}>
            Close
          </button>
        </div>
      </div>
    </div>
  )
}
