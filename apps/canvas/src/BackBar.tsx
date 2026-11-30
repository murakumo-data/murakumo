import { ArrowLeft } from 'lucide-react'
import { useEffect } from 'react'

/** The way back to the list of sources: a bar that stays at the top of the pane while you scroll,
 * and Escape does the same (unless you are typing in a field). */
export function BackBar({ onBack, label = 'All sources', title }: { onBack: () => void; label?: string; title?: string }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return
      const target = e.target as HTMLElement | null
      if (target && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))) return
      onBack()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onBack])
  return (
    <div className="back-bar">
      <button type="button" className="back-bar__button" onClick={onBack} title={`${label} (Esc)`}>
        <ArrowLeft size={14} aria-hidden="true" />
        <span>{label}</span>
      </button>
      {title && <span className="back-bar__title">{title}</span>}
    </div>
  )
}
