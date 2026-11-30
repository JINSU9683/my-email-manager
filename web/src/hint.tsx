import { createContext, useContext, useId, useState, type ReactNode } from 'react'
import { InfoToggle } from './info-toggle.tsx'

// 설정 화면은 설명을 항목 옆 (i)로 접어 두고 누르면 편다(2026-12-01 사용자 결정).
// 같은 부품을 쓰는 초기 구축 마법사는 이 범위 밖이라 설명을 지금처럼 펼쳐 둔다.
export const FoldedContext = createContext(false)

export type Hint = { folded: boolean; open: boolean; id: string; toggle: ReactNode; text: ReactNode }

/** 설명 하나. 접힌 화면에서는 `toggle`을 항목 옆에, `text`(펼쳤을 때만)를 그 아래에 둔다.
 * 펼친 화면에서는 `toggle`이 없고 `text`가 원래 요소(`original`)다. */
export function useHint(
  content: ReactNode,
  { original, className = 'muted', inLabel = false }: { original?: (content: ReactNode) => ReactNode; className?: string; inLabel?: boolean } = {},
): Hint {
  const folded = useContext(FoldedContext)
  const [open, setOpen] = useState(false)
  const id = useId()
  if (!folded) return { folded, open, id, toggle: null, text: original ? original(content) : <p className={className}>{content}</p> }
  return {
    folded,
    open,
    id,
    toggle: <InfoToggle open={open} controls={id} inLabel={inLabel} onToggle={() => setOpen(!open)} />,
    text: open ? <span id={id} className={`info-text ${className}`}>{content}</span> : null,
  }
}
