import { useEffect, useState } from 'react'
import { ChevronDown } from 'lucide-react'
import { Button } from './components/ui/button'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from './components/ui/collapsible'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogTitle } from './components/ui/dialog'
import { Textarea } from './components/ui/textarea'
import { formatCompactTokens } from './lib/format-tokens'

// 문맥 관리 설계 "화면"·"문맥 내역"·"수동 압축". 모든 글은 글자 그대로 보인다(링크·HTML을 만들지 않는다).
export type ContextPart = { key: string; tokens: number }
export type ContextValue = { tokens: number; limit: number; threshold: number; estimated: boolean; auto_compact?: boolean; auto_compact_pct?: number; breakdown?: ContextPart[]; last_compaction?: { created_at: string } | null }
export type Compaction = { id: number; turn_id: number | null; trigger: string; summary: string; before: number; after: number | null; created_at: string }

const count = (value: number) => value.toLocaleString('ko-KR')
const PARTS: [string, string][] = [['system', '시스템 프롬프트'], ['tools', '도구 설명'], ['summary', '대화 요약'], ['messages', '메시지'], ['tool_results', '도구 결과'], ['reserve', '자동 압축 예약'], ['free', '남은 공간']]
const WARNING = 20
const CRITICAL = 5
const INSTRUCTIONS_MAX = 500

// 전체 한도는 문맥 창(num_ctx)이다. 자동 압축까지 남은 비율은 부풀리지 않게 내림한다.
function contextLabel(value: ContextValue): { text: string; level: 'normal' | 'warning' | 'critical' } {
  const limit = Math.max(1, value.limit)
  let text = `문맥 ${value.estimated ? '약 ' : ''}${formatCompactTokens(value.tokens)} / ${formatCompactTokens(value.limit)}토큰`
  if (value.auto_compact === false) return { text: `${text} · 자동 압축 꺼짐`, level: 'normal' }
  const left = Math.max(0, Math.floor((value.threshold - value.tokens) * 100 / limit))
  if (left > WARNING) return { text, level: 'normal' }
  text += ` · 자동 압축까지 ${left}%`
  return { text, level: left <= CRITICAL ? 'critical' : 'warning' }
}

function Details({ value }: { value: ContextValue }) {
  const limit = Math.max(1, value.limit)
  const parts = PARTS.map(([key, label]) => ({ key, label, tokens: Math.max(0, value.breakdown?.find(p => p.key === key)?.tokens ?? 0) }))
  const share = (tokens: number) => `${Math.round(tokens * 1000 / limit) / 10}%`
  return <>
    <p className="tabular-nums">사용 {value.estimated ? '약 ' : ''}{count(value.tokens)}토큰 / 창 {count(value.limit)}토큰 · 압축 한계 {count(value.threshold)}토큰</p>
    <div className="qa-context-bar" aria-hidden>{parts.filter(p => p.tokens > 0).map(p => <span key={p.key} className={`qa-context-part-${p.key}`} style={{ width: `${p.tokens * 100 / limit}%` }} title={p.label} />)}</div>
    <ul className="qa-context-parts">{parts.map(p => <li key={p.key}><span className={`qa-context-swatch qa-context-part-${p.key}`} aria-hidden /><span>{p.label}</span><span className="tabular-nums">{count(p.tokens)}토큰 · {share(p.tokens)}</span></li>)}</ul>
    <p>자동 압축: {value.auto_compact === false ? '끔' : `켬 · 시점 ${value.auto_compact_pct ?? 100}%`}</p>
    <p>마지막 압축: {value.last_compaction ? new Date(value.last_compaction.created_at).toLocaleString('ko-KR') : '없음'}</p>
  </>
}

// 채팅 바(입력창 아래 줄, 모델 고르기 옆)의 문맥 표시와 [압축].
export function ContextBar({ developer, value, disabled, onCompact, open, onOpenChange }: {
  developer: boolean
  value: ContextValue
  disabled: boolean
  onCompact: (instructions: string) => void
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const [asking, setAsking] = useState(false)
  const [instructions, setInstructions] = useState('')
  const label = contextLabel(value)
  const percent = Math.round(100 * value.tokens / Math.max(1, value.limit))
  const compactButton = <Button variant="ghost" size="sm" disabled={disabled} onClick={() => { onOpenChange(false); setAsking(true) }}>압축</Button>
  return <>
    <Button variant="ghost" size="sm" className={`qa-context qa-context-${label.level} h-auto min-h-8 max-w-full whitespace-normal text-left tabular-nums`} title={label.text} onClick={() => onOpenChange(true)}>
      {developer ? label.text : `문맥 ${percent}%`}
    </Button>
    {developer && compactButton}
    <Dialog open={open || asking} onOpenChange={visible => {
      if (!visible) { onOpenChange(false); setAsking(false) }
    }}>
      <DialogContent className={asking ? undefined : 'qa-context-details'} aria-describedby={undefined}>
        {!asking ? <>
        <DialogTitle>문맥 내역</DialogTitle>
        {!developer && <p>{label.text}</p>}
        <Details value={value} />
        {!developer && compactButton}
        </> : <>
        <DialogTitle>대화 압축</DialogTitle>
        <DialogDescription>지금까지의 대화를 요약으로 바꿔 문맥을 줄입니다. 지시문은 요약할 때 함께 전합니다.</DialogDescription>
        <label htmlFor="qa-compact-instructions" className="text-sm">지시문(선택)</label>
        <Textarea id="qa-compact-instructions" maxLength={INSTRUCTIONS_MAX} value={instructions} onChange={e => setInstructions(e.target.value)} />
        <small className="text-muted-foreground tabular-nums">남은 글자 {INSTRUCTIONS_MAX - instructions.length}자</small>
        <DialogFooter>
          <Button variant="outline" onClick={() => setAsking(false)}>취소</Button>
          <Button disabled={disabled} onClick={() => { setAsking(false); onCompact(instructions); setInstructions('') }}>압축</Button>
        </DialogFooter>
        </>}
      </DialogContent>
    </Dialog>
  </>
}

const compactionText = (trigger: string, before: number, after: number) => `대화를 압축함 · ${trigger === 'manual' ? '수동' : '자동'} · 약 ${count(before)} → ${count(after)}토큰`

// 압축 표시 한 줄. 요약이 있으면 눌러서 글자 그대로 편다.
export function CompactionMarker({ trigger, before, after, summary }: { trigger: string; before: number; after: number; summary?: string }) {
  const text = compactionText(trigger, before, after)
  if (summary === undefined) return <p className="qa-compaction">{text}</p>
  return <Collapsible className="qa-compaction">
    <CollapsibleTrigger className="group qa-compaction-trigger"><span>{text}</span><ChevronDown className="size-3.5 transition-transform group-data-[state=open]:rotate-180" aria-hidden /></CollapsibleTrigger>
    <CollapsibleContent><div className="qa-compaction-summary">{summary}</div></CollapsibleContent>
  </Collapsible>
}

// 진행 줄. 새 사건이 없어도 1초마다 다시 그린다.
export function CompactingLine({ started }: { started: number }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => { const timer = window.setInterval(() => setNow(Date.now()), 1000); return () => window.clearInterval(timer) }, [])
  return <p className="qa-progress" role="status">대화 압축 중 · {Math.max(0, Math.floor((now - started) / 1000))}초</p>
}
