export type QaFailure = {
  code: string; error?: string; stage?: string; span?: string; last_ok_span?: string
  cause?: string; exception?: string; causes?: string[]; http_status?: number; at?: string
}

export type QaEvent = {
  failure?: QaFailure | null
  seq: number; t: number; type: string; node?: string; stage?: string; call?: number
  status?: string; id?: string; name?: string; args?: Record<string, unknown>; parent_id?: string
  invocation?: 'manual' | 'automatic'; forced?: boolean; seconds?: number; repeated?: boolean
  summary?: Record<string, number>; attempt?: number; text?: string; reset?: boolean; outcome?: string
  unsourced_count?: number; missing?: string[]; removed_count?: number; kept?: number
  removed?: { text: string; reason: string }[]; truncated?: boolean
  error?: string; detail?: string
  input?: number; cached_input?: number; output?: number
  tokens?: number | { input?: number; cached_input?: number; output?: number }; limit?: number
  threshold?: number; estimated?: boolean; trigger?: string; before?: number; after?: number | null; code?: string
}

type Step = { stage?: string; tool?: string; elapsed_s?: number; seconds?: number; forced?: boolean; [key: string]: unknown }
export type QaProcess = { events?: QaEvent[]; truncated?: boolean; nodes?: Step[]; steps?: Step[]; searched?: unknown[]; research_count?: number; removed?: { text: string; reason: string }[]; disabled?: Record<string, string[]> }

const TOOLS: Record<string, string> = {
  semantic_search: '근거 찾기', find_evidence: '근거 찾기', explore: '읽기/탐색',
  search_evidence: '근거 검색', read_mail: '메일 읽기', read_file: '메일·첨부 읽기', grep: '글자 찾기',
  sh: '원문 찾기·읽기', sql_search: '질의 조회', count_mails: '메일 개수 조회', list_mails: '메일 목록 조회',
  list_unreplied: '미회신 목록 조회', digest_period: '기간 정리', find_people: '사람 찾기',
  find_attachment: '첨부 파일로 메일 찾기', ask_image: '이미지에 묻기', get_thread: '스레드 읽기',
  thread_status: '스레드 상태 보기', grep_mail: '글자 찾기', plan: '하위 질문 목록',
  check_plan: '하위 질문 확인', calculate: '계산', read_thread: '스레드 읽기', read_wiki: '위키 읽기',
  research: '다시 검색', submit_answer: '답변 작성', check_coverage: '답 점검', check_coverage_list: '목록 대조',
  read_skill: '스킬 읽기', recall: '근거 다시 읽기',
  grade_evidence: '후보 근거 검토', explore_model: '탐색 계획 검토', report: '근거 보고',
}
const SUMMARY: Record<string, [string, string]> = {
  evidence_count: ['근거', '개'], mail_count: ['메일', '통'], research_count: ['다시 검색', '회'],
  missing_count: ['빠진 항목', '개'], count: ['결과', '개'],
}

// 실제로 끝난 호출은 제외한다. 같은 도구가 반복돼도 진행 줄은 한 줄로 유지한다.
export function readerActivity(events: QaEvent[]) {
  const calls = indexToolActivity(events)
  const active = events.findLast(e => e.type === 'tool_start' && !calls.get(e.seq)?.end)
  if (active) {
    const label = active.name && Object.hasOwn(TOOLS, active.name) ? TOOLS[active.name] : '자료 확인'
    return label + ' 중'
  }
  const latest = events.findLast(e => ['assistant_delta', 'assistant_text', 'draft_delta', 'draft', 'verify', 'stage', 'tool_end'].includes(e.type))
  if (latest?.type === 'draft_delta' && !latest.reset) return '답변 작성 중'
  if (latest?.type === 'draft') return ['accepted', 'final'].includes(latest.outcome ?? '') ? '근거 확인 중' : '답변 보완 중'
  if (latest?.type === 'verify') return '답변 정리 중'
  if (latest?.type === 'tool_end') return '자료 검토 중'
}

type MainText = {
  seq: number
  body: string
  answer: string
  spoken?: string
  draft?: QaEvent
  order?: number
}

// 옛 기록은 설명과 제출 답이 모두 draft_delta였다. 같은 호출의 확정 사건을 우선한다.
export function mainTexts(events: QaEvent[], running = false) {
  const calls = new Map<string, MainText>()
  const rows = new Map<number, MainText>()
  let count = 0
  let latest: MainText | undefined
  for (const e of events) {
    if (!['assistant_delta', 'assistant_text', 'draft_delta', 'draft'].includes(e.type)) continue
    const key = e.attempt != null ? String(e.attempt) : 'call-' + (e.call ?? 0)
    let item = calls.get(key)
    if (!item) {
      item = { seq: e.seq, body: '', answer: '' }
      calls.set(key, item)
      rows.set(e.seq, item)
    }
    latest = item
    if (e.reset) {
      item.body = ''
      item.answer = ''
    }
    if (e.type === 'assistant_delta') item.body += e.text ?? ''
    if (e.type === 'draft_delta') item.answer += e.text ?? ''
    if (e.type === 'assistant_text') item.spoken = (item.spoken ?? '') + (e.text ?? '')
    if (e.type === 'draft') item.draft = e
  }
  for (const item of calls.values()) {
    // 빈 종료 사건은 앞선 조각을 닫되, 초안 행과 번호를 만들지 않는다.
    if (item.draft && !item.draft.text?.trim()) {
      rows.delete(item.seq)
      continue
    }
    const streaming = running && item === latest && item.spoken == null && item.answer.trim()
    if (item.draft || streaming) item.order = ++count
  }
  return { rows, count, latest }
}

export function latestDraft(events: QaEvent[]) {
  const { latest } = mainTexts(events)
  if (!latest) return
  const { draft, spoken, answer, body } = latest
  if (draft?.outcome && !['accepted', 'final'].includes(draft.outcome)) return
  if (!draft && spoken != null) return
  const text = draft ? draft.text : (answer || body)
  if (text?.trim()) return { text, isDraft: !!draft || !!answer }
}

export function coreArgument(name: string | undefined, input: unknown): string {
  if (!input || typeof input !== 'object') return ''
  const args = input as Record<string, unknown>
  const value = name === 'sh' ? args.command : name === 'read_skill' ? args.name
    : Object.values(args).find(v => typeof v === 'string' || typeof v === 'number')
  return typeof value === 'string' || typeof value === 'number' ? String(value).replace(/\s+/g, ' ').trim() : ''
}

export function toolLabel(name?: string): string {
  if (!name) return '도구'
  return Object.hasOwn(TOOLS, name) ? `${name}(${TOOLS[name]})` : name
}
export const SUBAGENT_STAGE_LABELS = {
  qa_semantic_search: toolLabel('semantic_search'),
  qa_explore: toolLabel('explore'),
}
export const isSubagent = (name?: string) => name === 'semantic_search' || name === 'explore'

export function activitySummary(summary?: QaEvent['summary'], includeZero = false) {
  return Object.entries(summary ?? {}).filter(([, value]) => includeZero || value !== 0).map(([key, value]) => {
    const [label, unit] = SUMMARY[key] ?? [key, '개']
    return `${label} ${value.toLocaleString('ko-KR')}${unit}`
  }).join(' · ')
}

export function indexToolActivity(events: QaEvent[]) {
  // 일부 모델은 호출 ID를 다음 응답에서 다시 쓴다. 현재 실행 중인 호출과만 짝짓는다.
  type Call = { end?: QaEvent; result?: QaEvent; skill?: QaEvent; steps: QaEvent[] }
  const calls = new Map<number, Call>()
  const pending = new Map<string, Call>()
  for (const event of events) {
    if (event.type === 'tool_start' && event.id) {
      const call = { steps: [] }
      calls.set(event.seq, call)
      pending.set(event.id, call)
    } else if (event.type === 'tool_end' && event.id) {
      const call = pending.get(event.id)
      if (call) call.end = event
      pending.delete(event.id)
    } else if (event.type === 'skill_activated' && event.id) {
      const call = pending.get(event.id)
      if (call) call.skill = event
    } else if (event.parent_id) {
      const call = pending.get(event.parent_id)
      if (!call) continue
      if (event.type === 'subagent_result') call.result = event
      else call.steps.push(event)
    }
  }
  return calls
}

export const activityStatus = (turnStatus: string, end?: QaEvent) => end?.status ?? (
  ['running', 'stopped', 'failed'].includes(turnStatus) ? turnStatus : 'unknown'
)

export type AgentActivity = { start: QaEvent; end?: QaEvent; status: string; steps: QaEvent[]; summary: string }

export function agentActivity(seq: number, status: string, process: QaProcess, events = process.events ?? []): AgentActivity | undefined {
  const start = events.find(event => event.seq === seq && event.type === 'tool_start')
  if (start) {
    const call = indexToolActivity(events).get(seq)
    return { start, end: call?.end ?? call?.result, steps: call?.steps ?? [],
      status: activityStatus(status, call?.end ?? call?.result),
      summary: call?.result ? activitySummary(call.result.summary, true) : recordedAgentSummary(call?.end?.summary),
    }
  }
  const step = process.steps?.[-seq - 1]
  if (!step || !isSubagent(step.tool)) return
  const summary = Object.fromEntries(Object.entries(step).filter(([key, value]) => key in SUMMARY && typeof value === 'number')) as QaEvent['summary']
  const legacy = { seq, t: 0, type: 'tool_start', name: step.tool, args: step.conditions as QaEvent['args'] }
  return { start: legacy, status: 'unknown', steps: [], summary: recordedAgentSummary(summary) }
}

export function recordedAgentSummary(summary?: QaEvent['summary']) {
  const text = activitySummary(summary)
  return text ? `턴 집계 · ${text}` : ''
}
