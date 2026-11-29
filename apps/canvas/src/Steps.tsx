import { Check, Circle, Copy, Dot, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'

import { api, type NextStep } from './api'

// What to do next: each step from a new project to one that runs on its own, checked against the
// project as it is (`murakumo next` in a terminal). The next one is open, with why it matters, a
// button that does it here, and the command that does it in a terminal.

export function StepsPanel({
  revision,
  onOpen,
  startJob,
  onMessage,
}: {
  revision: string
  onOpen: (panel: string) => void
  startJob: (kind: string, options?: Record<string, unknown>) => Promise<unknown>
  onMessage: (text: string, tone: 'info' | 'error') => void
}) {
  const [steps, setSteps] = useState<NextStep[] | null>(null)
  const [open, setOpen] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    api.nextSteps().then(
      (r) => {
        setSteps(r.steps)
        setLoading(false)
      },
      (e) => {
        setLoading(false)
        onMessage(e instanceof Error ? e.message : String(e), 'error')
      },
    )
  }, [onMessage])
  useEffect(load, [load, revision])

  if (!steps) return <p className="muted">Looking at the project…</p>
  const next = steps.find((s) => s.status === 'next')
  const shown = open ?? next?.key ?? null
  const done = steps.filter((s) => s.status === 'done').length

  const act = (step: NextStep) => {
    const action = step.action
    if (!action) return
    if (action.panel) onOpen(action.panel)
    else if (action.job) startJob(action.job, action.options ?? {})
  }

  return (
    <div className="steps">
      <div className="steps__head">
        <p className="muted small">
          {next ? (
            <>
              {done} of {steps.length} done. Next: <strong>{next.title}</strong>.
            </>
          ) : (
            'All set: it fetches, loads, builds and checks.'
          )}
        </p>
        <button className="icon-button" aria-label="Check again" title="Check again" onClick={load} disabled={loading}>
          <RefreshCw size={14} className={loading ? 'spin' : undefined} />
        </button>
      </div>
      <ol className="steps__list">
        {steps.map((step, i) => (
          <li key={step.key} className={`steps__item steps__item--${step.status}`}>
            <button className="steps__title" aria-expanded={shown === step.key} onClick={() => setOpen(shown === step.key ? '' : step.key)}>
              <span className="steps__mark" aria-label={step.status}>
                {step.status === 'done' ? <Check size={14} /> : step.status === 'optional' ? <Dot size={14} /> : <Circle size={12} />}
              </span>
              <span>
                {i + 1}. {step.title}
              </span>
            </button>
            <p className="steps__detail small">{step.detail}</p>
            {shown === step.key && (
              <div className="steps__body">
                <p className="muted small">{step.why}</p>
                {step.problems.length > 0 && (
                  <ul className="steps__problems small">
                    {step.problems.map((p) => (
                      <li key={p}>{p}</li>
                    ))}
                  </ul>
                )}
                <p className="small">
                  <span className="muted">In the canvas:</span> {step.canvas}
                </p>
                <div className="steps__command">
                  <code>{step.command}</code>
                  <button
                    className="icon-button"
                    aria-label="Copy the command"
                    title="Copy the command"
                    onClick={() => {
                      navigator.clipboard?.writeText(step.command.split('   ')[0]).then(
                        () => onMessage('Copied.', 'info'),
                        () => {},
                      )
                    }}
                  >
                    <Copy size={13} />
                  </button>
                </div>
                {step.action && step.status !== 'done' && (
                  <button className="button button--small button--primary" onClick={() => act(step)}>
                    {step.action.job ? step.title : `Open ${step.action.panel === 'issues' ? 'Problems' : step.action.panel === 'suggestions' ? 'suggestions' : step.action.panel}`}
                  </button>
                )}
              </div>
            )}
          </li>
        ))}
      </ol>
    </div>
  )
}
