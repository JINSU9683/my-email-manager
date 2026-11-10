import type { ReactNode } from 'react'

export function FilterChip({ children, onRemove, onEdit, label, disabled = false }: {
  children: ReactNode; onRemove: () => void; onEdit?: () => void; label: string; disabled?: boolean
}) {
  return <span className="filter-chip">
    {onEdit ? <button disabled={disabled} onClick={onEdit}>{children}</button> : <span className="filter-chip-label">{children}</span>}
    <button aria-label={`${label} 필터 지우기`} disabled={disabled} onClick={onRemove}>×</button>
  </span>
}
