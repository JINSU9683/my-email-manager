import { Check, ChevronDown, ExternalLink, GitBranch, LoaderCircle, Wrench, X } from 'lucide-react'
import { CallValue } from './qa-call-value'
import { readSpan, spanValues } from './qa-calls'
import { HttpError } from './http'
import { useEffect, useState, useId, type MouseEventHandler } from 'react'
import { ChatContainerContent, ChatContainerRoot } from './components/prompt-kit/chat-container'
import { Sheet, SheetClose, SheetContent, SheetDescription, SheetTitle } from './components/ui/sheet'
import { activitySummary, toolLabel, type AgentActivity, type QaEvent } from './qa-events'

function Status({ status }: { status: string }) {
  const done = status === 'ok' || status === 'done'
  const running = status === 'running'
  const failed = status === 'failed' || status === 'error' || status === 'timeout'
  const Icon = running ? LoaderCircle : done ? Check : failed || status === 'stopped' ? X : Wrench
  const text = running ? '실행 중' : done ? '완료' : status === 'stopped' ? '중지됨'
    : status === 'timeout' ? '시간 초과' : failed ? '실패' : '상태 기록 없음'
  return <span className="qa-activity-status" data-status={status}><Icon className="size-3.5" aria-hidden />{text}</span>
}

type TraceTarget = { turn: number; span?: string }

function InlineCall({ target, args, status }: { target: TraceTarget; args?: QaEvent['args']; status: string }) {
  const { turn, span } = target
  const [row, setRow] = useState<ReturnType<typeof spanValues>>()
  const [error, setError] = useState('')
  useEffect(() => {
    if (!span || status === 'running') return
    const controller = new AbortController()
    readSpan(turn, span, controller.signal).then(records => {
      if (controller.signal.aborted) return
      if (records.filter(r => r.phase === 'start').length > 1) {
        setError('같은 호출 ID가 반복되어 반환값을 구분할 수 없습니다.')
        return
      }
      setRow(spanValues(records))
    }).catch(e => {
      if (!controller.signal.aborted) setError(e instanceof HttpError && e.status === 404
        ? '이 호출의 상세 기록이 없습니다.' : '상세 기록을 불러오지 못했습니다. 닫았다가 다시 열어 주세요.')
    })
    return () => controller.abort()
  }, [turn, span, status])
  const input = row?.input ?? args
  const message = !span ? '호출을 식별할 수 없어 상세 기록을 표시하지 않습니다.'
    : status === 'running' ? '결과를 기다리고 있습니다.' : error || (!row ? '상세 기록을 불러오는 중입니다.' : '반환값이 기록되지 않았습니다.')
  return <div className="qa-inline-call">
    {input != null && <><h5>입력</h5><CallValue value={input} /></>}
    <h5>출력</h5>
    {row?.error && <p className="qa-call-error">{row.error}</p>}
    {row?.truncated && <p className="qa-inline-notice">기록 크기 제한으로 일부 내용이 생략되었습니다.</p>}
    {row?.output != null ? <CallValue value={row.output} /> : <p className="qa-inline-notice">{message}</p>}
  </div>
}

export function ToolActivity({ name, status, args, summary, meta, onOpen, target }: {
  target?: TraceTarget
  name: string; status: string; args?: QaEvent['args']; summary?: string; meta?: string
  onOpen?: MouseEventHandler<HTMLButtonElement>
}) {
  const [open, setOpen] = useState(false)
  const hasArgs = !!args && Object.keys(args).length > 0
  const description = useId()
  const label = <><span className="qa-activity-name">{name}</span><Status status={status} />
    {summary && <span className="qa-activity-meta">{summary}</span>}
    {meta && <span className="qa-activity-meta">{meta}</span>}</>
  if (onOpen) return <button type="button" className="qa-activity-row qa-agent-trigger" aria-label={`${name} 내역 보기`}
    aria-describedby={description} onClick={onOpen}>
    <GitBranch className="size-4" aria-hidden /><span id={description} className="qa-activity-description">{label}</span>
    <ExternalLink className="qa-activity-arrow size-3.5" aria-hidden />
  </button>
  if (!hasArgs && !summary && !target) return <div className="qa-activity-row">{label}</div>
  return <details className="qa-activity-detail" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary className="qa-activity-row">{label}<ChevronDown className="qa-activity-arrow size-3.5" aria-hidden /></summary>
    <div className="qa-activity-data">
      {target ? open && <InlineCall key={[target.turn, target.span, status].join('-')} target={target} status={status} args={args} />
        : hasArgs && <><h5>입력</h5><CallValue value={args} /></>}
    </div>
  </details>
}

export function AgentActivityPanel({ activity, mobile, onClose, restoreFocus, traceTurn }: {
  traceTurn?: number
  activity: AgentActivity; mobile: boolean; onClose: () => void; restoreFocus: () => void
}) {
  const { start, end, status, steps, summary } = activity
  const endings = new Map(steps.filter(step => step.type === 'subagent_step' && step.status !== 'running').map(step => [step.id, step]))
  const starts = new Set(steps.filter(step => step.status === 'running').map(step => step.id))
  const task = start.args?.task ?? start.args?.query
  const title = toolLabel(start.name)
  const closeIcon = <X className="size-4" aria-hidden />
  const content = <>
      <header className="qa-agent-header">
        {mobile ? <SheetTitle>{title}</SheetTitle> : <h3>{title}</h3>}
        {mobile && <SheetDescription>서브에이전트 작업 내역</SheetDescription>}
        <Status status={status} />
        {traceTurn && summary && <span className="qa-call-count">{summary}</span>}
        {mobile ? <SheetClose className="qa-agent-close" aria-label="서브에이전트 내역 닫기">{closeIcon}</SheetClose>
          : <button type="button" className="qa-agent-close" aria-label="서브에이전트 내역 닫기" onClick={onClose}>{closeIcon}</button>}
      </header>
      <ChatContainerRoot className="qa-agent-history">
        <ChatContainerContent className="qa-agent-content">
          {!traceTurn && typeof task === 'string' && <section className="qa-agent-request"><h4>맡긴 요청</h4><p>{task}</p></section>}
          {!traceTurn && !!start?.args && Object.keys(start.args).some(key => key !== 'task' && key !== 'query') && <details className="qa-agent-arguments">
            <summary>요청 조건</summary><CallValue value={start.args} />
          </details>}
          {steps.map(step => {
            if (step.type === 'subagent_text') return step.text && <div key={step.seq} className="qa-assistant-text">{step.text}{step.truncated && '…'}</div>
            if (step.status !== 'running' && starts.has(step.id)) return null
            const finished = endings.get(step.id)
            const unfinished = status === 'running' || status === 'failed' || status === 'stopped' ? status : 'unknown'
            return <ToolActivity key={step.seq} name={toolLabel(step.name)} status={finished?.status ?? unfinished}
              target={traceTurn ? { turn: traceTurn, span: step.id ? 's:' + step.id : undefined } : undefined}
              args={step.args} summary={activitySummary(finished?.summary)} />
          })}
          {!steps.length && status !== 'running' && <p className="qa-agent-empty">저장된 상세 작업 내역이 없습니다.</p>}
          {traceTurn ? <section className="qa-agent-result">
            <h4>서브에이전트 입출력</h4>
            <InlineCall key={[traceTurn, start.seq, status, end?.type].join('-')} target={{ turn: traceTurn, span: start.id ? 't:' + start.id : undefined }} args={start.args} status={status} />
          </section> : (end || summary) && <section className="qa-agent-result"><h4>실행 결과</h4>{summary && <p>{summary}</p>}<Status status={status} /></section>}
        </ChatContainerContent>
      </ChatContainerRoot>
  </>
  return mobile ? <Sheet open onOpenChange={open => { if (!open) onClose() }}>
    <SheetContent className="qa-agent-sheet w-full sm:max-w-none" showCloseButton={false}
      onCloseAutoFocus={event => { event.preventDefault(); restoreFocus() }}>{content}</SheetContent>
  </Sheet> : <aside className="qa-agent-sheet qa-agent-aside" aria-label={title}>{content}</aside>
}
