import type { KeyboardEvent, MouseEvent } from 'react'

/** 설명 (i). label 안에서는 button 대신 span을 쓴다(button은 label이 가리키는 칸이 되어 버린다).
 * label 안의 (i)는 화면 읽기에서 숨겨 칸 이름("API 키")에 "설명"이 붙지 않게 한다. 마우스로 누를 때
 * label이 칸을 누르지 않도록 기본 동작을 막는다. 글자 i는 CSS로 그려 label 글에 섞이지 않게 한다. */
export function InfoToggle({ open, controls, inLabel, onToggle }: { open: boolean; controls: string; inLabel: boolean; onToggle: () => void }) {
  const click = (event: MouseEvent) => { event.preventDefault(); event.stopPropagation(); onToggle() }
  const key = (event: KeyboardEvent) => {
    if (event.key !== 'Enter' && event.key !== ' ') return
    event.preventDefault(); onToggle()
  }
  const title = open ? '설명 닫기' : '설명 보기'
  if (inLabel) return <span className="info-tip" aria-hidden="true" title={title} onClick={click} />
  return <span role="button" tabIndex={0} className="info-tip" aria-label="설명" aria-expanded={open} aria-controls={controls} title={title} onClick={click} onKeyDown={key} />
}
