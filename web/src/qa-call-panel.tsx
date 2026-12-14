import { useEffect, useMemo, useState } from 'react'
import { Bot, Check, Copy, ListTree, Maximize2, Minimize2, RefreshCw, Search, Terminal, Wrench, X } from 'lucide-react'
import { Sheet, SheetClose, SheetContent, SheetDescription, SheetTitle } from './components/ui/sheet'
import { HttpError, request } from './http'
import { CallValue } from './qa-call-value'
import { activitySummary } from './qa-events'
import { callTree, fullCall, readSpan, traceCalls, type CallRow, type TraceIndex, type TraceRecord } from './qa-calls'
import type { QaEvent, QaFailure } from './qa-events'
import './qa-call-panel.css'

const tabs = ['입력', '출력', '원본', '시간'] as const
type Tab = typeof tabs[number]
const icons = { 모델: Bot, 도구: Wrench, 서브에이전트: ListTree, 터미널: Terminal, 기타: ListTree }
const states: Record<string, string> = { running: '실행 중', done: '완료', ok: '완료', failed: '실패', error: '오류', timeout: '시간 초과', stopped: '중지됨', interrupted: '종료 기록 없음', cut: '출력 잘림', refused: '거부됨', rejected: '거부됨', repeated: '반복' }
const format = (value: unknown) => typeof value === 'string' ? value : JSON.stringify(value, null, 2)
const seconds = (n?: number) => n == null ? '—' : n.toFixed(3) + '초'

function CallContent({ row }: { row: CallRow }) {
  const [tab, setTab] = useState<Tab>('입력')
  const [copied, setCopied] = useState('')
  const timing = { '시작 경과': seconds(row.start), '실행 시간': seconds(row.seconds),
    '종료 경과': seconds(row.start != null && row.seconds != null ? row.start + row.seconds : undefined) }
  const count = activitySummary(row.summary, true)
  const missing = tab === '출력' && row.output == null && row.status !== 'running'
  const data = tab === '입력' ? row.input : tab === '출력' ? row.output
    : tab === '원본' ? row.raw : { ...timing, ...row.timing }
  const text = data == null ? '' : tab === '원본' ? JSON.stringify(data, null, 2) : format(data)
  const Icon = icons[row.kind]
  const copy = async () => {
    try { await navigator.clipboard.writeText(text); setCopied('복사됨') }
    catch { setCopied('복사 실패') }
  }
  useEffect(() => {
    if (!copied) return
    const id = setTimeout(() => setCopied(''), 1800)
    return () => clearTimeout(id)
  }, [copied])
  return <section className="qa-call-view" aria-label="선택한 호출">
    <div className="qa-call-title"><Icon size={19} /><strong>{row.name}</strong>
      <span data-state-label={row.status}>{states[row.status ?? ''] ?? row.status ?? '상태 미기록'}</span>
    </div>
    <p className="qa-call-meta">{row.kind} · {row.seq != null ? '이벤트 #' + row.seq : '상세 기록'} · {seconds(row.seconds)} {row.span && ' · ' + row.span}{row.parent && ' ← ' + row.parent}</p>
    {count && <p className="qa-call-count">{count}</p>}
    {row.truncated && <p className="qa-call-hint">크기 제한으로 일부 내용이 생략되었습니다.</p>}
    {row.error && <p className="qa-call-error">오류 · {row.error}</p>}
    <div className="qa-call-tabs" role="group" aria-label="표시 항목">
      {tabs.map(t => <button key={t} aria-pressed={tab === t} onClick={() => { setCopied(''); setTab(t) }}>{t}</button>)}
      <button className="qa-call-copy" disabled={!text} onClick={copy} aria-label="현재 내용 복사">
        {copied === '복사됨' ? <Check size={15} /> : <Copy size={15} />}<span aria-live="polite">{copied || '복사'}</span>
      </button>
    </div>

    {tab === '원본' && !row.detail && <p className="qa-call-hint">{row.indexed ? '상세 기록 목록 JSON' : '실행 이벤트 JSON'}</p>}
    {tab === '시간' ? <div className="qa-call-time"><dl>{Object.entries(timing).map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>{row.timing && Object.values(row.timing).some(Boolean) && <pre>{format(row.timing)}</pre>}</div>
      : missing ? <p className="qa-call-placeholder">{row.detail ? '이 호출에는 반환값이 기록되지 않았습니다.' : '상세 기록이 없어 실제 반환값을 확인할 수 없습니다.'}</p>
        : (tab === '입력' || tab === '출력') && data != null ? <CallValue key={tab} value={data} />
        : text ? <pre key={tab} tabIndex={0}>{text}</pre>
        : <p className="qa-call-placeholder">{tab === '출력' && row.status === 'running' ? '결과를 기다리고 있습니다.' : tab + ' 내용이 기록되지 않았습니다.'}</p>}
  </section>
}

export function CallPanel({ id, events, running, seq, trigger, failure, sourceGone, onClose }: {
  id: number; events: QaEvent[]; running: boolean; sourceGone: boolean; seq?: number; failure?: QaFailure | null; trigger: HTMLElement; onClose: () => void
}) {
  const [wide, setWide] = useState(false)
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState(seq == null ? '' : 'event-' + seq)
  const [index, setIndex] = useState<TraceIndex>()
  const [loaded, setLoaded] = useState<{ index?: TraceIndex; span: string; records?: TraceRecord[] }>()
  const [notice, setNotice] = useState('상세 기록 불러오는 중…')
  const [reload, setReload] = useState(0)
  // 토큰마다 대용량 색인을 다시 읽지 않고, 호출이 끝났을 때만 갱신한다.
  const completed = running ? events.findLast(e => e.type === 'tool_end' || e.type === 'model_end'
    || (e.type === 'subagent_step' && e.status !== 'running'))?.seq : undefined
  useEffect(() => {
    if (completed == null) return
    const timer = setTimeout(() => setReload(n => n + 1), 650)
    return () => clearTimeout(timer)
  }, [completed])
  useEffect(() => {
    const controller = new AbortController()
    if (sourceGone) return
    request<TraceIndex>('/qa/turns/' + id + '/trace', undefined, controller.signal).then(value => {
      if (controller.signal.aborted) return
      setIndex(value)
      setNotice(value.truncated ? '일부 기록이 생략되었습니다.' : value.lines ? '이전 형식의 상세 기록은 이벤트와 별도로 표시합니다.' : '')
    }).catch(error => {
      if (controller.signal.aborted) return
      setLoaded(undefined)
      setIndex(undefined)
      setNotice(error instanceof HttpError && error.status === 404
        ? '상세 기록이 없어 실행 이벤트만 표시합니다.' : '상세 기록을 불러오지 못했습니다. 새로고침해 주세요.')
    })
    return () => controller.abort()
  }, [id, running, reload, sourceGone])
  const calls = useMemo(() => callTree(traceCalls(events, running, sourceGone ? undefined : index)), [events, running, index, sourceGone])
  const failureInfo = failure ?? events.findLast(e => e.failure)?.failure ?? index?.failure ?? index?.records?.findLast(r => r.failure)?.failure
  const rows = calls.filter(c => [c.kind, c.name, c.argument, c.span, c.error, c.status, states[c.status ?? ''], c.span === failureInfo?.span && failureInfo?.code].join(' ').toLowerCase().includes(query.trim().toLowerCase()))
  const row = rows.find(c => c.key === selected)
    ?? rows.find(c => failureInfo?.span && c.span === failureInfo.span)
    ?? rows.find(c => c.detail || (c.indexed && c.span !== 'turn'))
    ?? rows[0]
  const span = row?.indexed ? row.span : undefined
  useEffect(() => {
    if (!span) return
    const controller = new AbortController()
    readSpan(id, span, controller.signal)
      .then(records => {
        if (controller.signal.aborted) return
        setLoaded({ span, records, index })
      }).catch(() => { if (!controller.signal.aborted) setLoaded({ span, index }) })
    return () => controller.abort()
  }, [id, span, index])
  const current = span && loaded?.span === span && loaded.index === index ? loaded : undefined
  const full = current?.records ? fullCall(row, current.records) : row
  const loadError = current && !current.records ? '호출 내용을 가져오지 못했습니다. 새로고침해 주세요.' : ''
  return <Sheet open onOpenChange={open => { if (!open) onClose() }}>
    <SheetContent className={'qa-calls w-full gap-0 ' + (wide ? 'sm:max-w-none' : 'sm:max-w-[980px]')} showCloseButton={false}
      onCloseAutoFocus={e => { e.preventDefault(); trigger.focus() }}>
      <header>
        <ListTree size={20} /><SheetTitle>호출 상세</SheetTitle>
        <SheetDescription>턴 #{id}</SheetDescription>
        <button aria-label="기록 새로고침" title="새로고침" onClick={() => { setNotice('상세 기록 불러오는 중…'); setReload(reload + 1) }}><RefreshCw size={16} /></button>
        <button className="qa-call-expand" aria-label={wide ? '원래 크기' : '전체 화면'} onClick={() => setWide(!wide)}>
          {wide ? <Minimize2 size={16} /> : <Maximize2 size={16} />}</button>
        <SheetClose aria-label="호출 상세 닫기"><X size={18} /></SheetClose>
      </header>
      {failureInfo && <details className="qa-call-failure"><summary>{failureInfo.code} · {failureInfo.cause ?? failureInfo.stage ?? '실패 정보'}</summary>
        <pre>{format(failureInfo)}</pre></details>}
      <div className="qa-call-layout">
        <div className="qa-call-list">
          <label><Search size={15} /><input type="search" aria-label="호출 검색" placeholder="호출명, 입력, 상태, 오류 검색" value={query} onChange={e => { setQuery(e.target.value); if (row) setSelected(row.key) }} /></label>
          <div className="qa-call-items">
            {rows.map(c => {
              const Icon = icons[c.kind]
              return <button key={c.key} data-depth={c.depth} aria-pressed={row === c} onClick={() => setSelected(c.key)}>
                <Icon size={16} /><span><strong>{c.name}</strong>
                  {c.preview && <span className="qa-call-argument" title={c.argument}>{c.preview}</span>}
                  <small>{c.seq != null ? '#' + c.seq : '기록'} · {c.kind}{c.seconds != null && ' · ' + seconds(c.seconds)}</small></span>
                <i data-status={c.error ? 'failed' : c.status} />
              </button>
            })}
          </div>
          {!!row && <select aria-label="호출 선택" value={row.key} onChange={e => setSelected(e.target.value)}>
            {rows.map(c => <option key={c.key} value={c.key}>{c.seq != null ? '#' + c.seq : '기록'} · {c.kind} · {'↳ '.repeat(c.depth)}{c.name}{c.preview && ' · ' + c.preview}</option>)}
          </select>}
        </div>
        {span && !full.detail && !loadError ? <p className="qa-call-placeholder">호출 내용 불러오는 중…</p>
          : row ? <CallContent key={row.key} row={full} /> : <p className="qa-call-placeholder">{query ? '검색 결과가 없습니다.' : '표시할 호출이 없습니다.'}</p>}
      </div>
      {(sourceGone || loadError || notice) && <footer role="status">{sourceGone ? '출처가 삭제되어 상세 기록을 표시하지 않습니다.' : loadError || notice}</footer>}
    </SheetContent>
  </Sheet>
}
