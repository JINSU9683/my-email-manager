export type QaEvent = {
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
  research: '다시 검색', submit_answer: '답변 작성', check_coverage: '답 점검',
  read_skill: '스킬 읽기', recall: '근거 다시 읽기',
  grade_evidence: '후보 근거 검토', explore_model: '탐색 계획 검토', report: '근거 보고',
}
const SUMMARY: Record<string, [string, string]> = {
  evidence_count: ['근거', '개'], mail_count: ['메일', '통'], research_count: ['다시 검색', '회'],
  missing_count: ['빠진 항목', '개'], count: ['결과', '개'],
}

export function latestDraft(events: QaEvent[]) {
  const last = events.findLast(e => e.type === 'draft' || e.type === 'draft_delta')
  if (!last) return ''
  if (last.type === 'draft') return !last.outcome || ['accepted', 'final'].includes(last.outcome) ? last.text ?? '' : ''
  let text = ''
  for (const event of events) {
    if (event.type !== 'draft_delta' || (event.attempt ?? 1) !== (last.attempt ?? 1)) continue
    text = (event.reset ? '' : text) + (event.text ?? '')
  }
  return text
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
