import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Brain, ChevronDown } from 'lucide-react'
import { request } from './http'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from './components/ui/collapsible'
import { Steps, StepsContent, StepsItem, StepsTrigger } from './components/prompt-kit/steps'
import { TextShimmer } from './components/prompt-kit/text-shimmer'
import { Tool } from './components/prompt-kit/tool'

export type QaEvent = { seq: number; t: number; type: string; node?: string; stage?: string; call?: number; status?: string; id?: string; name?: string; args?: Record<string, unknown>; forced?: boolean; seconds?: number; repeated?: boolean; summary?: Record<string, number>; attempt?: number; text?: string; reset?: boolean; outcome?: string; unsourced_count?: number; missing?: string[]; removed_count?: number; kept?: number; removed?: { text: string; reason: string }[]; input?: number; cached_input?: number; output?: number }
type Step = { stage?: string; tool?: string; elapsed_s?: number; seconds?: number; forced?: boolean; [key: string]: unknown }
export type QaProcess = { events?: QaEvent[]; truncated?: boolean; nodes?: Step[]; steps?: Step[]; searched?: unknown[]; research_count?: number; removed?: { text: string; reason: string }[] }
const STAGES: Record<string, string> = { prepare: '질문 준비 중', compact: '이전 대화 요약', agent: '질문 검토 중', tools: '근거 찾는 중', verify: '근거 확인 중', finalize: '마무리 · 한도 도달', compose: '근거 확인 끝 · 답변 정리' }
const TOOLS: Record<string, string> = { semantic_search: '근거 찾기', find_evidence: '근거 찾기', explore: '읽기·탐색', search_evidence: '근거 검색', read_mail: '메일 읽기', read_file: '메일·첨부 읽기', grep: '글자 찾기', sh: '원문 찾기·읽기', sql_search: '질의 조회', count_mails: '메일 개수 조회', list_mails: '메일 목록 조회', list_unreplied: '미회신 목록 조회', digest_period: '기간 정리', find_people: '사람 찾기', find_attachment: '첨부 파일로 메일 찾기', ask_image: '이미지에 묻기', get_thread: '스레드 읽기', thread_status: '스레드 상태 보기', grep_mail: '글자 찾기', plan: '하위 질문 목록', check_plan: '하위 질문 확인', calculate: '계산', read_thread: '스레드 읽기', read_wiki: '위키 읽기', research: '다시 검색', submit_answer: '답변 작성', check_coverage: '답 점검' }
const REASONS: Record<string, string> = { unsupported: '근거가 뒷받침하지 않음', unsourced: '출처가 없음', forced_search: '근거를 찾지 않아 자동 검색', coverage: '빠진 항목이 있어 다시 찾기', plan: '하위 질문 목록에 남은 항목', invalid: '형식 오류 · 도구 호출 교정' }
// 모델 대기 줄의 이름. 서브 에이전트 호출도 model_start를 내므로 단계별로 부른다.
const MODELS: Record<string, string> = { qa_main: '메인 에이전트', qa_semantic_search: '근거 찾기', qa_explore: '읽기·탐색', qa_verify: '근거 확인', qa_inquiry: '문의 판정', qa_digest_rank: '기간 정리 고르기', qa_compact: '대화 요약', qa_coverage: '답 점검', qa_image: '이미지 모델' }
// Stored events may predate the stage rename.
MODELS.qa_reader = MODELS.qa_explore
MODELS.qa_evidence = MODELS.qa_semantic_search
const SUMMARY: Record<string, string> = { evidence_count: '근거', mail_count: '메일', research_count: '다시 검색', missing_count: '빠진 항목', count: '결과' }

function Draft({ attempt, text }: { attempt: number; text: string }) {
  const [expanded, setExpanded] = useState(false)
  const [long, setLong] = useState(false)
  const content = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const element = content.current
    if (!element) return
    const measure = () => setLong(element.scrollHeight > 192)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [text])
  return <div className="qa-draft"><p className="font-medium">근거 확인 전 초안 {attempt}</p><div ref={content} className="whitespace-pre-wrap" style={{ lineHeight: '24px', maxHeight: expanded ? undefined : 192, overflow: expanded ? undefined : 'hidden' }}>{text}</div>{long && <button type="button" onClick={() => setExpanded(!expanded)}>{expanded ? '접기' : '펼치기'}</button>}</div>
}

// 메인 모델 호출 하나의 생각 글. 받는 중에는 펼쳐 블록 안에서 아래로 따라가고, 끝나면 접는다. 사용자가 연 상태는 지킨다.
function Thinking({ text, live }: { text: string; live: boolean }) {
  const [manual, setManual] = useState<boolean | null>(null)
  const body = useRef<HTMLDivElement>(null)
  const stick = useRef(true)
  const open = manual ?? live
  useLayoutEffect(() => {
    const element = body.current
    if (element && open && live && stick.current) element.scrollTop = element.scrollHeight
  }, [text, open, live])
  return <Collapsible className="qa-thinking" open={open} onOpenChange={setManual}>
    <CollapsibleTrigger className="group qa-thinking-trigger">
      <Brain className="size-3.5" aria-hidden />
      {live ? <TextShimmer>생각 중</TextShimmer> : <span>생각</span>}
      <span className="tabular-nums">· {text.length.toLocaleString()}자</span>
      <ChevronDown className="size-3.5 transition-transform group-data-[state=open]:rotate-180" aria-hidden />
    </CollapsibleTrigger>
    <CollapsibleContent>
      <div ref={body} className="qa-thinking-body" onScroll={e => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24 }}>{text}</div>
    </CollapsibleContent>
  </Collapsible>
}

// 인용 표시를 뺀 본문. 마지막 초안이 최종 답과 같으면 과정에서 다시 보이지 않는다.
const plain = (text: string) => text.replace(/\[(\d+)\](\(#cite-[\d-]+\))?/g, '').replace(/\s+/g, ' ').trim()

export function ProcessView({ turn, latest, traceEnabled, tokenText, answer }: {
  turn: { id: number; status: string; process: QaProcess; events?: QaEvent[]; elapsed_s?: number; started_at: string; finished_at: string | null; research_count: number; truncated?: boolean; tokens?: { input: number; cached_input: number; output: number } }
  latest: boolean; traceEnabled: boolean; tokenText: (t: { input: number; cached_input: number; output: number }) => string; answer?: string | null
}) {
  const [manual, setManual] = useState<boolean | null>(null)
  const [trace, setTrace] = useState<string[] | null>(null)
  const [error, setError] = useState('')
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => { if (turn.status !== 'running') return; const timer = window.setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(timer) }, [turn.status])
  const events = turn.events ?? turn.process.events ?? []
  const elapsed = Math.floor(turn.status === 'running' ? Math.max(0, (now - Date.parse(turn.started_at)) / 1000) : turn.elapsed_s ?? Math.max(0, (Date.parse(turn.finished_at ?? turn.started_at) - Date.parse(turn.started_at)) / 1000))
  const rows: { key: number; content: React.ReactNode }[] = []
  const attempts = new Set<number>()
  const thoughts = new Set<number>()
  for (const event of events) {
    if (event.type === 'thinking_delta' && !thoughts.has(event.call ?? 0)) {
      const call = event.call ?? 0
      thoughts.add(call)
      const text = events.filter(e => e.type === 'thinking_delta' && (e.call ?? 0) === call).map(e => e.text ?? '').join('')
      const live = turn.status === 'running' && !events.some(e => e.type === 'model_end' && e.call === call)
      if (text) rows.push({ key: event.seq, content: <Thinking text={text} live={live} /> })
    }
    if (event.type === 'stage') rows.push({ key: event.seq, content: <p>{STAGES[event.node ?? ''] ?? event.node} · {event.t.toFixed(1)}초</p> })
    if (event.type === 'tool_start') {
      const end = events.find(e => e.type === 'tool_end' && e.id === event.id)
      const args = event.args ?? {}
      const core = Object.entries(args).filter(([, v]) => typeof v === 'string' || typeof v === 'number').map(([k, v]) => `${k}: ${String(v)}`).join(' · ')
      // 0인 수(다시 검색 0회)와 0.1초 미만 시간은 보이지 않는다(2026-11-26 e2e: "다시 검색 0회 · 0.0초"가 줄마다 반복).
      const summary = Object.entries(end?.summary ?? {}).filter(([, n]) => n !== 0).map(([k, n]) => `${SUMMARY[k] ?? k} ${n}${k.includes('research') ? '회' : k.includes('mail') ? '통' : '개'}`).join(' · ')
      rows.push({ key: event.seq, content: <Tool toolPart={{ type: `${TOOLS[event.name ?? ''] ?? event.name}${event.forced ? ' · 자동' : ''}${end?.repeated ? ' · 같은 조건 재호출' : ''}${core ? ` · ${core}` : ''}${end ? ` · ${[summary, (end.seconds ?? 0) >= 0.1 ? `${(end.seconds ?? 0).toFixed(1)}초` : ''].filter(Boolean).join(' · ')}` : ''}`, state: !end ? 'input-streaming' : end.status === 'ok' || end.status === 'done' ? 'output-available' : 'output-error', input: args }} /> })
    }
    if ((event.type === 'draft' || event.type === 'draft_delta') && !attempts.has(event.attempt ?? 1)) {
      const attempt = event.attempt ?? 1
      attempts.add(attempt)
      const full = events.find(e => e.type === 'draft' && e.attempt === attempt)
      let text = ''
      for (const delta of events.filter(e => e.type === 'draft_delta' && e.attempt === attempt)) text = delta.reset ? delta.text ?? '' : text + (delta.text ?? '')
      // 번호는 메인 호출 번호가 아니라 이 턴에서 몇 번째 초안인지다.
      const body = full?.text ?? text
      if (turn.status !== 'running' && answer && plain(body) === plain(answer)) continue
      rows.push({ key: event.seq, content: <Draft attempt={attempts.size} text={body} /> })
    }
    if (event.type === 'draft' && event.outcome && !['accepted', 'final'].includes(event.outcome)) {
      const detail = event.outcome === 'unsourced' && typeof event.unsourced_count === 'number'
        ? <span>출처 없는 문장 {event.unsourced_count}개</span>
        : event.outcome === 'forced_search'
          ? <span>근거를 찾지 않아 자동 검색</span>
          : event.outcome === 'coverage' && Array.isArray(event.missing)
            ? <details><summary>빠진 항목 {event.missing.length}개</summary>{event.missing.map((item, i) => <p key={i}>{item}</p>)}</details>
            : event.outcome === 'plan' && Array.isArray(event.missing)
              ? <span>하위 질문 목록에 남은 항목 {event.missing.length}개</span>
            : event.outcome === 'coverage'
              ? <span>빠진 항목</span>
              : event.outcome === 'verify'
                ? <span>근거 확인 뒤 다시 쓰기{typeof event.removed_count === 'number' && ` · 뺀 단위 ${event.removed_count}개`}</span>
                : event.outcome === 'invalid'
                  ? <span>형식 오류(도구 호출 교정)</span>
                  : <span>{REASONS[event.outcome] ?? event.outcome}</span>
      rows.push({ key: -event.seq, content: <details><summary>되돌림 · {detail}</summary>{['coverage', 'plan'].includes(event.outcome) && Array.isArray(event.missing) ? event.missing.map((item, i) => <p key={i}>{item}</p>) : detail}</details> })
    }
    if (event.type === 'verify') rows.push({ key: event.seq, content: <div><p>근거 확인 결과 · 남긴 단위 {event.kept ?? 0}개</p>{!!event.removed?.length && <details><summary>뺀 문장 {event.removed.length}개</summary>{event.removed.map((r, i) => <p className="whitespace-pre-wrap" key={i}>{r.text} · {REASONS[r.reason] ?? r.reason}</p>)}</details>}</div> })
  }
  const model = events.filter(e => e.type === 'model_start').at(-1)
  const waiting = turn.status === 'running' && !!model && !events.some(e => e.type === 'model_end' && e.call === model.call && e.stage === model.stage && e.seq > model.seq)
  const loadTrace = async () => { try { setTrace((await request<{ lines: string[] }>(`/qa/turns/${turn.id}/trace`)).lines) } catch { setError('이 턴에는 상세 기록이 없습니다.') } }
  // 끝난 턴의 과정은 접어 둔다. 답보다 길게 펼쳐져 있었다(2026-11-26 e2e).
  void latest
  return <Steps className="qa-process" open={manual ?? turn.status === 'running'} onOpenChange={setManual}>
    <StepsTrigger>과정 · {events.filter(e => e.type === 'stage').length || turn.process.nodes?.length || 0}단계 · {elapsed}초</StepsTrigger>
    <StepsContent>{!!turn.tokens && turn.tokens.input + turn.tokens.output > 0 && <div className="qa-progress">{tokenText(turn.tokens)}</div>}
      {events.length ? rows.map(r => <StepsItem key={r.key}>{r.content}</StepsItem>) : <>
        {(turn.process.nodes ?? []).map((s, i) => <StepsItem key={i}>{STAGES[s.stage ?? ''] ?? s.stage} · {s.elapsed_s ?? 0}초</StepsItem>)}
        {(turn.process.steps ?? []).map((s, i) => <StepsItem key={i}><p>{TOOLS[s.tool ?? ''] ?? s.tool}{s.forced ? ' · 자동' : ''} · {s.seconds ?? 0}초</p>{s.conditions != null && <details><summary>인자 JSON</summary><pre>{JSON.stringify(s.conditions, null, 2)}</pre></details>}</StepsItem>)}
        <p>다시 검색 {turn.process.research_count ?? turn.research_count}회</p>{!!turn.process.searched?.length && <details><summary>찾아본 조건</summary><pre>{JSON.stringify(turn.process.searched, null, 2)}</pre></details>}
        {!!turn.process.removed?.length && <details><summary>뺀 내용과 이유</summary>{turn.process.removed.map((r, i) => <p key={i}>{r.text} · {REASONS[r.reason] ?? r.reason}</p>)}</details>}
      </>}
      {(turn.truncated || turn.process.truncated) && <p>일부 과정이 생략됨</p>}
      {waiting && <TextShimmer className="tabular-nums">{MODELS[model.stage ?? ''] ?? '모델'} 생각 중 · {Math.max(0, elapsed - Math.floor(model.t))}초</TextShimmer>}
      {traceEnabled && <div className="qa-trace">{trace === null ? <button type="button" onClick={() => void loadTrace()}>상세 기록 불러오기</button> : trace.map((line, i) => <details key={i}><summary>상세 기록 {i + 1}</summary><pre>{line}</pre></details>)}{error && <p role="status">{error}</p>}</div>}
    </StepsContent>
  </Steps>
}
