import { Check } from 'lucide-react'
import { useEffect, useState } from 'react'
import { api, type SecretStatus, type SignedIn, type SignInField, type SignInForm, type State } from './api'

type Run = (action: () => Promise<State>) => Promise<boolean>

/** A pasted endpoint (host:port/database, or a whole URL) spread over the host, port and
 * database fields, as a PostgreSQL or Redshift console shows it. */
export function spread(kind: string, key: string, value: string, values: Record<string, string>): Record<string, string> {
  const next = { ...values, [key]: value }
  if (key !== 'host' || !['postgres', 'redshift'].includes(kind)) return next
  const match = value.trim().match(/^(?:[a-z+]+:\/\/)?(?:[^@/]+@)?([^:/?]+)(?::(\d+))?(?:\/([^?]+))?/i)
  if (!match || (!match[2] && !match[3])) return next
  return { ...next, host: match[1], ...(match[2] ? { port: match[2] } : {}), ...(match[3] ? { database: match[3] } : {}) }
}

/** Whether a field is asked, given the other answers (a key file only for key-pair sign-in). */
export function asked(field: SignInField, values: Record<string, string>): boolean {
  return !field.when || Object.entries(field.when).every(([key, allowed]) => allowed.includes(values[key] ?? ''))
}

/** Whether the form can be sent: every asked, required field given, or its secret already kept. */
export function complete(form: SignInForm, values: Record<string, string>): boolean {
  return form.fields.every(
    (f) => !asked(f, values) || !f.required || (values[f.key] ?? '').trim() !== '' || (f.kept === 'secret' && form.secrets[f.key]?.set),
  )
}

/** Sign a source in to a database with what you would type into any client for it. Shared
 * settings go in murakumo.yaml; your user and secrets go in this project's .env under names of
 * this source's own, so variables in your shell are never used. Typing a value again replaces it. */
export function SignIn({
  source,
  kind,
  run,
  onBack,
  onSignedIn,
  load = () => api.signInForm(source, kind),
  submit = (k, values) => api.signIn(source, k, values),
  embedded = false,
}: {
  source: string
  kind?: string
  run: Run
  onBack?: () => void
  onSignedIn?: () => void
  load?: () => Promise<SignInForm>
  submit?: (kind: string, values: Record<string, string>) => Promise<State & { signed_in: SignedIn }>
  embedded?: boolean // inside another form: no way back, no heading, no tables to browse
}) {
  const [form, setForm] = useState<SignInForm | null>(null)
  const [values, setValues] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [signed, setSigned] = useState<SignedIn | null>(null)

  useEffect(() => {
    load().then(
      (f) => {
        setForm(f)
        setValues(f.values)
      },
      (e) => setError(e instanceof Error ? e.message : String(e)),
    )
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [source, kind])

  if (!form) {
    return (
      <div className={embedded ? undefined : 'sources'}>
        {onBack && (
          <button className="link-button" onClick={onBack}>
            ← All sources
          </button>
        )}
        {error ? <p className="stack__problem stack__problem--error">{error}</p> : <p className="muted small">Loading…</p>}
      </div>
    )
  }

  const set = (key: string, value: string) => setValues({ ...values, [key]: value })
  const settle = (key: string) => setValues(spread(form.kind, key, values[key] ?? '', values))
  const sso = form.fields.some((f) => f.key === 'auth') && values.auth === 'sso'

  const signIn = async () => {
    setBusy(true)
    setError(null)
    setSigned(null)
    try {
      const sent = Object.fromEntries(form.fields.filter((f) => asked(f, values)).map((f) => [f.key, values[f.key] ?? '']))
      const answer = await submit(form.kind, sent)
      setSigned(answer.signed_in)
      await run(async () => answer)
      const fresh = await load()
      setForm(fresh)
      setValues(fresh.values)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className={embedded ? undefined : 'sources'}>
      {onBack && (
        <button className="link-button" onClick={onBack}>
          ← All sources
        </button>
      )}
      {!embedded && (
        <h3 className="section__title">
          Sign in to {form.label}: {source}
        </h3>
      )}
      <p className="muted small">{form.help}</p>
      <p className="muted small">
        Shared settings go in <code>murakumo.yaml</code>. Your user, password, key or token are kept in this project’s{' '}
        <code>.env</code> (never committed), for this source only: variables in your shell are not used. Type one again to change
        it.
      </p>
      {form.from_environment && (
        <p className="muted small">This source signs in with environment variables today. Signing in here replaces that.</p>
      )}
      {form.fields
        .filter((f) => asked(f, values))
        .map((f) => (
          <div key={f.key}>
            <label className="settings__row settings__row--stacked">
              <span>
                {f.label}
                {!f.required && <span className="muted"> (optional)</span>} {f.kept === 'secret' && <SavedBadge status={form.secrets[f.key]} />}
              </span>
              {f.choices ? (
                <select className="input" value={values[f.key] || f.default} onChange={(e) => set(f.key, e.target.value)}>
                  {f.choices.map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  className="input"
                  type={f.kept === 'secret' ? 'password' : 'text'}
                  placeholder={
                    f.kept === 'secret' && form.secrets[f.key]?.set ? 'Saved. Type a new one to change it' : f.placeholder
                  }
                  value={values[f.key] ?? ''}
                  onChange={(e) => set(f.key, e.target.value)}
                  onBlur={() => settle(f.key)}
                  onPaste={(e) => {
                    const text = e.clipboardData.getData('text')
                    if (f.key === 'host' && text) {
                      e.preventDefault()
                      setValues(spread(form.kind, f.key, text, values))
                    }
                  }}
                  autoComplete={f.kept === 'secret' ? 'new-password' : 'off'}
                />
              )}
            </label>
            {f.help && <p className="muted small">{f.help}</p>}
          </div>
        ))}
      {error && <p className="stack__problem stack__problem--error">{error}</p>}
      {signed && (
        <p className="small">
          Signed in as <strong>{signed.user}</strong>
          {form.kind === 'aws' && signed.database !== 'AWS' && (
            <>
              . {signed.database} {signed.schemas.length ? `has ${signed.schemas.slice(0, 3).join(', ')}${signed.schemas.length > 3 ? '…' : ''}` : 'can be read, and is empty so far'}
            </>
          )}
          {signed.role ? (
            <>
              {' '}
              with role <strong>{signed.role}</strong>
            </>
          ) : null}
          {signed.warehouse ? (
            <>
              {' '}
              on <strong>{signed.warehouse}</strong>
            </>
          ) : null}
          {form.kind !== 'aws' && (
            <>
          . {signed.database} has {signed.schemas.length} {signed.schemas.length === 1 ? 'schema' : 'schemas'}
          {signed.schemas.length > 0 && `: ${signed.schemas.slice(0, 6).join(', ')}${signed.schemas.length > 6 ? '…' : ''}`}
            </>
          )}
          .
        </p>
      )}
      <div className="stack__buttons">
        <button className="button button--primary" disabled={busy || !complete(form, values)} onClick={signIn}>
          {busy ? (sso ? 'Waiting for your browser…' : 'Signing in…') : signed || form.signed_in ? 'Sign in again' : 'Sign in'}
        </button>
        {(signed || form.signed_in) && onSignedIn && !embedded && (
          <button className="button" onClick={onSignedIn}>
            Browse tables
          </button>
        )}
      </div>
      {form.extra && (
        <p className="muted small">
          Needs <code>murakumo[{form.extra}]</code>: <code>uv tool install 'murakumo[canvas,{form.extra}]'</code>.
        </p>
      )}
    </div>
  )
}

export function SavedBadge({ status }: { status?: SecretStatus }) {
  if (!status?.set) return null
  return (
    <span className="badge badge--quiet" title={status.from === 'file' ? `Kept in .env as ${status.name}` : `Set in the environment as ${status.name}`}>
      <Check size={11} /> {status.from === 'file' ? 'saved' : 'from the environment'}
    </span>
  )
}
