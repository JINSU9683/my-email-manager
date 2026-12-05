import { Check, ChevronDown, ExternalLink, GitBranch, LoaderCircle, Wrench, X } from 'lucide-react'
import { useId, type MouseEventHandler } from 'react'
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

export function ToolActivity({ name, status, args, summary, meta, onOpen }: {
  name: string; status: string; args?: QaEvent['args']; summary?: string; meta?: string
  onOpen?: MouseEventHandler<HTMLButtonElement>
}) {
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
  if (!hasArgs && !summary) return <div className="qa-activity-row">{label}</div>
  return <details className="qa-activity-detail">
    <summary className="qa-activity-row">{label}<ChevronDown className="qa-activity-arrow size-3.5" aria-hidden /></summary>
    <div className="qa-activity-data">
      {hasArgs && <><h5>인자 JSON</h5><pre>{JSON.stringify(args, null, 2)}</pre></>}
      {summary && <><h5>실행 결과</h5><p>{summary}</p></>}
    </div>
  </details>
}

export function AgentActivityPanel({ activity, mobile, onClose, restoreFocus }: {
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
        {mobile ? <SheetClose className="qa-agent-close" aria-label="서브에이전트 내역 닫기">{closeIcon}</SheetClose>
          : <button type="button" className="qa-agent-close" aria-label="서브에이전트 내역 닫기" onClick={onClose}>{closeIcon}</button>}
      </header>
      <ChatContainerRoot className="qa-agent-history">
        <ChatContainerContent className="qa-agent-content">
          {typeof task === 'string' && <section className="qa-agent-request"><h4>맡긴 요청</h4><p>{task}</p></section>}
          {!!start?.args && Object.keys(start.args).some(key => key !== 'task' && key !== 'query') && <details className="qa-agent-arguments">
            <summary>요청 조건</summary><pre>{JSON.stringify(start.args, null, 2)}</pre>
          </details>}
          {steps.map(step => {
            if (step.type === 'subagent_text') return step.text && <div key={step.seq} className="qa-assistant-text">{step.text}{step.truncated && '…'}</div>
            if (step.status !== 'running' && starts.has(step.id)) return null
            const finished = endings.get(step.id)
            const unfinished = status === 'running' || status === 'failed' || status === 'stopped' ? status : 'unknown'
            return <ToolActivity key={step.seq} name={toolLabel(step.name)} status={finished?.status ?? unfinished}
              args={step.args} summary={activitySummary(finished?.summary)} />
          })}
          {!steps.length && status !== 'running' && <p className="qa-agent-empty">저장된 상세 작업 내역이 없습니다.</p>}
          {(end || summary) && <section className="qa-agent-result"><h4>실행 결과</h4>{summary && <p>{summary}</p>}<Status status={status} /></section>}
        </ChatContainerContent>
      </ChatContainerRoot>
  </>
  return mobile ? <Sheet open onOpenChange={open => { if (!open) onClose() }}>
    <SheetContent className="qa-agent-sheet w-full sm:max-w-none" showCloseButton={false}
      onCloseAutoFocus={event => { event.preventDefault(); restoreFocus() }}>{content}</SheetContent>
  </Sheet> : <aside className="qa-agent-sheet qa-agent-aside" aria-label={title}>{content}</aside>
}
