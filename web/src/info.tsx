import type { ReactNode } from 'react'
import { FoldedContext, useHint } from './hint.tsx'

export function FoldedHints({ children }: { children: ReactNode }) {
  return <FoldedContext.Provider value>{children}</FoldedContext.Provider>
}

/** label 안 칸 설명. 접힌 화면에서는 칸 이름 바로 뒤에 (i)가 오고 펼친 설명은 칸 아래에 온다(CSS 순서). */
export function FieldHint({ children, className = 'muted', inLabel = true }: { children: ReactNode; className?: string; inLabel?: boolean }) {
  const hint = useHint(children, { original: content => <span className={className}>{content}</span>, className, inLabel })
  return <>{hint.toggle}{hint.text}</>
}

/** 제목과 바로 뒤의 설명 묶음. 접힌 화면에서는 제목 옆 (i)로 편다. 펼친 화면은 `<제목/>{children}` 그대로다. */
export function Titled({ as: Heading = 'h3', title, id, children }: { as?: 'h2' | 'h3' | 'h4'; title: ReactNode; id?: string; children: ReactNode }) {
  const hint = useHint(children, { original: content => content })
  if (!hint.folded) return <><Heading id={id}>{title}</Heading>{hint.text}</>
  return <><div className="info-title"><Heading id={id}>{title}</Heading>{hint.toggle}</div>{hint.open && <div id={hint.id} className="info-text info-block">{children}</div>}</>
}

/** 제목 없는 설명 묶음. 접힌 화면에서는 짧은 이름 옆 (i) 한 줄로, 펼친 화면은 `children` 그대로다. */
export function HintBlock({ label, children }: { label: string; children: ReactNode }) {
  const hint = useHint(children, { original: content => content })
  if (!hint.folded) return <>{hint.text}</>
  return <><div className="info-title muted">{label}{hint.toggle}</div>{hint.open && <div id={hint.id} className="info-text info-block">{children}</div>}</>
}
