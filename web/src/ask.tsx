import { Fragment, useEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from 'react'
import { CalendarDays, ListChecks, Slash, ArrowUp, Square, Sparkles, ChevronDown, MessagesSquare } from 'lucide-react'
import remarkGfm from 'remark-gfm'
import remarkParse from 'remark-parse'
import { unified } from 'unified'
import { HttpError, cachedRequest, request } from './http.ts'
import { MailListContent } from './mail-list.tsx'
import { QaModeSwitch } from './qa-mode'
import { useDeveloperMode } from './hooks/use-developer-mode'
import { CallPanel } from './qa-call-panel'
import type { QaFailure } from './qa-events'
import { TurnInspector } from './qa-inspector'
import { latestDraft, readerActivity } from './qa-events'
import { AnswerMarkdown, DraftPreview } from './markdown.tsx'
import { ViewerContent } from './viewer.tsx'
import './ask.css'
import { QaRoot } from './components/qa-root'
import { usePortalContainer } from './components/qa-root'
import { SidebarProvider, SidebarTrigger } from './components/ui/sidebar'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from './components/ui/collapsible'
import { Sheet, SheetContent, SheetTitle } from './components/ui/sheet'
import { ResizablePanelGroup, ResizablePanel, ResizableHandle } from './components/ui/resizable'
import { ChatContainerRoot, ChatContainerContent } from './components/prompt-kit/chat-container'
import { ScrollButton } from './components/prompt-kit/scroll-button'
import { PromptInput, PromptInputTextarea, PromptInputActions } from './components/prompt-kit/prompt-input'
import { MainModelPicker } from './qa-model-picker'
import { Message, MessageContent } from './components/prompt-kit/message'
import { Button } from './components/ui/button'
import { ConversationSidebar } from './qa-sidebar'
import { ProcessView } from './qa-process'
import { AgentActivityPanel } from './qa-activity'
import { agentActivity, SUBAGENT_STAGE_LABELS, type QaEvent, type QaProcess } from './qa-events'
import { CompactingLine, CompactionMarker, ContextBar, type Compaction, type ContextValue } from './qa-context'
import { searchedBeforeStart, searchedText } from './lib/searched'
import { useIsMobile } from './hooks/use-mobile'
import { CommandChip } from './command-chip'
import { SlashMenu } from './slash-menu'
import { BUILTIN_COMMANDS, SLASH_MENU_ID, filterCommands, leadingCommand, optionId, skillCommands, type CommandItem, type ListedSkill } from './slash-commands'

type Mail = { mail_id: number; gone: boolean; subject?: string; sender_name?: string | null; sender_address?: string | null; date?: string | null; summary?: string | null; has_attachment?: boolean }
type Excerpt = { seq?: number; text: string; fallback: string; part?: string; attachment_id: number | null; blob_hash: string | null }
// 이미지 모델의 답은 원문 글이 아니므로 뷰어 글 강조를 하지 않는다.
const imageAnswer = (excerpt?: Excerpt) => excerpt?.part === 'image_answer'
// 원문 글자가 아닌 근거(이미지 모델의 답, 첨부 이름)는 뷰어에서 글을 찾아 강조하지 않는다.
const noFind = (excerpt?: Excerpt) => imageAnswer(excerpt) || excerpt?.part === 'file_name'
type Citation = { number: number; kind: string; mail: Mail | null; excerpts: Excerpt[]; query: { tool?: string; expression?: string; result?: string; sources?: number[]; label?: string; count?: number; conditions?: Record<string, unknown>; mailbox_filter?: Record<string, string | string[] | number | boolean> | null; mails: Mail[] } | null }
function citationInfo(citation?: Citation, seq?: number) {
  const mail = citation?.mail
  const excerpt = citation?.excerpts.find(item => item.seq === seq) ?? citation?.excerpts[0]
  return {
    title: mail?.subject || citation?.query?.label || '출처',
    sender: mail?.sender_name || mail?.sender_address || '',
    date: mail?.date?.slice(0, 10),
    kind: citation?.query ? '조회 조건' : imageAnswer(excerpt) ? '이미지 해석' : excerpt?.attachment_id ? '첨부 파일' : '메일',
    description: excerpt?.text || excerpt?.fallback || '',
    gone: mail?.gone,
  }
}

type Process = QaProcess
type AnswerUnit = { text: string; verified: boolean; citations: number[] }
type Turn = { failure?: QaFailure | null; id: number; conversation_id: number; question: string; status: string; outcome: string | null; answer_md: string | null; answer_units?: AnswerUnit[]; citations: Citation[]; removed_count: number; not_found: string[]; notices: string[]; process: Process; events?: QaEvent[]; truncated?: boolean; stage?: string; elapsed_s?: number; started_at: string; finished_at: string | null; research_count: number; error: string | null }
type Conversation = { id: number; title: string; turns: Turn[]; compactions?: Compaction[] }
type Title = { id: number; title: string; running: boolean; updated_at: string }
type Selection = { turnId: number; number: number; mail: Mail | null; excerpt?: Excerpt }
const STAGES: Record<string, string> = { queued: '대기 중', prepare: '질문 준비 중', compact: '이전 대화 요약 중', agent: '질문 검토 중', tools: '근거 찾는 중', fallback: '찾은 근거 정리 중', verify: '근거 확인 중', finalize: '답변 정리 중', compose: '답변 정리 중', qa_main: '메인 에이전트', ...SUBAGENT_STAGE_LABELS, qa_verify: '근거 확인', qa_inquiry: '문의 판정', qa_compact: '대화 요약', qa_coverage: '답 점검', qa_route: '질문 분류' }
const NOTICES: Record<string, string> = { keyword_only: '의미 검색이 준비되지 않아 키워드 검색만 사용했습니다.', no_identity: '내 주소가 없어 나에게 온 메일과 미회신 여부를 확인할 수 없습니다.', limit_reached: '실행 한도에 도달해 지금까지 찾은 근거로 답했습니다.', inquiry_partial: '일부 메일의 문의 여부를 확인하지 못했습니다.', compact_failed: '대화를 압축하지 못해 줄인 문맥으로 이어 갔습니다.', general_answer: '메일 자료가 아닌 일반 지식으로 답했습니다.' }
const ERRORS: Record<string, string> = { interrupted: '서버가 다시 시작되어 실행이 끊겼습니다.', tools_unsupported: '이 모델은 표준 도구 호출을 지원하지 않습니다. 설정에서 도구 호출 방식을 JSON으로 바꾸세요.', verify_failed: '근거 확인에 실패했습니다. 확인하지 않은 답변은 표시하지 않습니다.', internal: '질문 실행에 실패했습니다.', llm_unavailable: '모델 연결을 사용할 수 없습니다.', timeout: '실행 시간이 초과되었습니다.', rate_limited: '모델 요청 한도에 도달했습니다. 잠시 뒤 다시 시도하세요.', source_gone: '실행 중 출처 메일에 접근할 수 없게 되었습니다.', context_full: '문맥이 가득 차 더 진행할 수 없습니다. 새 대화를 시작하세요.' }
// 근거 확인 실패 이유(end 사건의 detail, 설계 "근거 확인" 호출 실패 이유 구분). 실패 코드는 verify_failed 하나다.
const VERIFY_ERRORS: Record<string, string> = { connection: '근거 확인 모델에 연결하지 못했습니다. 설정 → LLM 단계에서 연결을 확인한 뒤 다시 시도하세요.', model_failed: '근거 확인 모델의 응답을 받지 못했습니다(형식 오류·출력 한도). 다시 시도하거나 근거 확인 모델을 바꾸세요.', timeout: '근거 확인 중 실행 시간이 다 됐습니다. 다시 시도하세요.', too_long: '근거 확인 모델의 입력 한도보다 긴 답 문장이 있습니다. 근거 확인 모델의 문맥 길이를 늘리세요.' }
function failureText(turn: Turn): string {
  const error = turn.error ?? 'internal'
  const detail = (turn.events ?? turn.process.events ?? []).find(event => event.type === 'end')?.detail
  if (error === 'verify_failed' && detail && VERIFY_ERRORS[detail]) return `${VERIFY_ERRORS[detail]} 확인하지 않은 답변은 표시하지 않습니다.`
  return ERRORS[error] ?? '질문 실행에 실패했습니다.'
}
const routeId = () => Number(/^#ask\/(\d+)$/.exec(window.location.hash)?.[1]) || null
// 질문 API와 같은 유니코드 문자 단위로 한도 초과를 검사한다.
const QUESTION_TOO_LONG = /^.{2001}/su
// 진행 중인 턴은 처음 받은 elapsed_s가 아니라 시작 시각에서 센다(2026-11-26 e2e: "0초"에 멈춰 보였다).
const seconds = (turn: Turn, now = Date.now()) => Math.floor(turn.status === 'running' ? Math.max(0, (now - Date.parse(turn.started_at)) / 1000) : turn.elapsed_s ?? Math.max(0, (Date.parse(turn.finished_at ?? new Date(now).toISOString()) - Date.parse(turn.started_at)) / 1000))
// 진행 줄은 새 사건이 없어도 1초마다 다시 그린다.
const SOURCE_WIDTH_KEY = 'mailmgr.qa.sourcePercent'
function sourcePercent() {
  try {
    const value = Number(localStorage.getItem(SOURCE_WIDTH_KEY))
    if (value > 0 && value < 100) return value
  } catch { /* 저장소를 쓸 수 없으면 기본 너비를 쓴다. */ }
  return 45
}

function RunningLine({ turn, activity }: { turn: Turn; activity?: string }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => { const timer = window.setInterval(() => setNow(Date.now()), 1000); return () => window.clearInterval(timer) }, [])
  // 동시 실행 상한이나 로컬 실행 때문에 기다리는 턴(문맥 관리 설계 "동시 실행").
  if (turn.stage === 'queued') return <p className="qa-progress" role="status">대기 중</p>
  return <p className="qa-progress" role="status">{activity ?? STAGES[turn.stage ?? 'prepare'] ?? '실행 중'} · {seconds(turn, now)}초</p>
}
const mails = (citation: Citation) => citation.mail ? [citation.mail] : citation.query?.mails ?? []
// 같은 메일은 출처 목록에 한 행만 보인다(질문 탭 설계 "출처"). 자기 번호가 있는 메일은 조회 조건 출처 아래에서 뺀다.
const ownMails = (citations: Citation[]) => new Set(citations.flatMap(c => c.mail ? [c.mail.mail_id] : []))
// 메일 자체를 가리키는 출처를 앞에 둔다. 조회 조건 출처가 앞번호여도 그 메일의 번호를 고른다.
const byMailFirst = (citations: Citation[]) => [...citations.filter(c => c.mail), ...citations.filter(c => !c.mail)]
// 누적 토큰 줄은 보이지 않는다(문맥 관리 설계 "화면"). 턴 누적은 평가·벤치마크에만 쓴다.

type Segment = { verified: boolean; text: string }
const answerParser = unified().use(remarkParse).use(remarkGfm)

// 확인되지 않은 문장은 다음 통과 단위 앞에 둔다. 표·목록 같은 블록은 통째로 그린다.
function answerSegments(markdown: string, units: AnswerUnit[]): Segment[] {
  if (!units.some(u => !u.verified)) return [{ verified: true, text: markdown }]
  const blocks = answerParser.parse(markdown).children.filter(node => node.type !== 'paragraph')
  const result: Segment[] = []
  let cursor = 0
  let from = 0
  let pending: string[] = []
  const flush = (at: number) => {
    if (markdown.slice(cursor, at).trim()) result.push({ verified: true, text: markdown.slice(cursor, at) })
    for (const text of pending) result.push({ verified: false, text })
    pending = []
    cursor = at
  }
  for (const unit of units) {
    if (!unit.verified) { if (unit.text.trim()) pending.push(unit.text.trim()); continue }
    const needle = unit.text.trim().split('\n')[0].slice(0, 40)
    let at = needle ? markdown.indexOf(needle, from) : -1
    if (at < 0) continue
    from = at + needle.length
    if (!pending.length) continue
    const blockStart = blocks.find(({ position }) => {
      const start = position?.start.offset
      const end = position?.end.offset
      return start !== undefined && end !== undefined && start <= at && at < end
    })?.position?.start.offset
    const line = markdown.lastIndexOf('\n', (blockStart ?? at) - 1) + 1
    if (blockStart !== undefined || /^[\s>#*+\-\d.)|]*$/.test(markdown.slice(line, at))) at = line
    flush(Math.max(cursor, at))
  }
  flush(markdown.length)
  return result
}

function initialSelection(turn?: Turn): Selection | null {
  if (!turn) return null
  const citation = byMailFirst(turn.citations).find(c => mails(c).some(m => !m.gone)) ?? turn.citations[0]
  return citation ? { turnId: turn.id, number: citation.number, mail: mails(citation).find(m => !m.gone) ?? null, excerpt: citation.excerpts[0] } : { turnId: turn.id, number: 0, mail: null }
}

function mailboxHref(filters: NonNullable<NonNullable<Citation['query']>['mailbox_filter']>) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(filters)) for (const item of Array.isArray(value) ? value : [value]) params.append(key, String(item))
  return `/?${params.toString()}#mail`
}

export function AskView() {
  return <QaRoot><AskContent /></QaRoot>
}

function QuestionText({ text, items }: { text: string; items: CommandItem[] }) {
  const command = leadingCommand(text, items)
  if (!command) return text
  return <><CommandChip item={command.item} />{command.rest && ' ' + command.rest}</>
}

function AskContent() {
  const developer = useDeveloperMode()
  const [inspection, setInspection] = useState<{ id: number; seq?: number; trigger: HTMLElement }>()
  useEffect(() => { if (!developer) setInspection(undefined) }, [developer])
  const [id, setId] = useState(routeId)
  const [conversation, setConversation] = useState<Conversation | null>(null)
  const [titles, setTitles] = useState<Title[]>([])
  const [selection, setSelection] = useState<Selection | null>(null)
  const [input, setInput] = useState<{ chip: CommandItem | null; text: string }>({ chip: null, text: '' })
  const { chip, text: draft } = input
  const [skills, setSkills] = useState<CommandItem[]>([])
  const [dismissed, setDismissed] = useState(false)
  const [helpOpen, setHelpOpen] = useState(false)
  const [contextOpen, setContextOpen] = useState(false)
  const [modelOpen, setModelOpen] = useState(false)
  const [inCommand, setInCommand] = useState(false)
  const [selectedCommand, setSelectedCommand] = useState<string | null>(null)
  const composer = useRef<HTMLDivElement>(null)
  const question = chip ? '/' + chip.name + ' ' + draft : draft
  const tooLong = QUESTION_TOO_LONG.test(question)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [sending, setSending] = useState(false)
  const submitting = useRef(false)
  const resumeOnMount = useRef(true)
  const [transport, setTransport] = useState<{ id: number; label: string } | null>(null)
  const [runningId, setRunningId] = useState<number | null>(null)
  const [traceEnabled, setTraceEnabled] = useState(false)
  const [sourceWidth, setSourceWidth] = useState(sourcePercent)
  const [sourcesOpen, setSourcesOpen] = useState(false)
  const [agentSelection, setAgentSelection] = useState<{ turnId: number; seq: number } | null>(null)
  const agentTrigger = useRef<HTMLButtonElement>(null)
  const [sidebarOpen, setSidebarOpen] = useState(() => { try { return localStorage.getItem('mailmgr.qa.sidebar') !== 'closed' } catch { return true } })
  const isMobile = useIsMobile()
  const portalContainer = usePortalContainer()
  const [image, setImage] = useState<{ url: string; alt: string } | null>(null)
  // 가져오기 시작일 이전 기간을 물었으면 근거가 없는 이유를 알린다.
  const [startDate, setStartDate] = useState<string | null>(null)
  useEffect(() => { void request<{ date: string | null }>('/settings/start-date').then((value) => setStartDate(value.date)).catch(() => {}) }, [])
  useEffect(() => {
    let cancelled = false
    void cachedRequest<{ agents: { stage: string; skills: ListedSkill[] | null }[] }>('/qa/tools')
      .then(({ agents }) => { if (!cancelled) setSkills(skillCommands(agents.find(agent => agent.stage === 'qa_main')?.skills ?? [])) })
      .catch(() => {})
    return () => { cancelled = true }
  }, [])
  const imageDialog = useRef<HTMLDialogElement>(null)
  const selectedTurn = conversation?.turns.find(t => t.id === selection?.turnId)
  const running = conversation?.turns.find(t => t.status === 'running')
  // 수동 압축은 대화 하나의 실행 자리를 쓴다(문맥 관리 설계 "수동 압축").
  const [compacting, setCompacting] = useState<{ cid: number; started: number } | null>(null)
  const [context, setContext] = useState<ContextValue | null>(null)
  // 다른 대화의 실행은 이 대화를 막지 않는다. 서버가 동시 실행 상한을 넘으면 대기열에 넣는다.
  const busy = sending || !!running || compacting?.cid === id
  const hasConversation = id !== null && conversation?.id === id && conversation.turns.length > 0
  const commands = [
    ...BUILTIN_COMMANDS.map(item => ({
      ...item,
      disabled: (busy && !['new', 'clear', 'model', 'help'].includes(item.name))
        || (!hasConversation && ['compact', 'context', 'rename'].includes(item.name)),
    })),
    ...skills,
  ]
  const menuOpen = helpOpen || (!chip && !dismissed && inCommand && /^\/[^\s]*$/.test(draft))
  const groups = filterCommands(helpOpen ? '' : draft.slice(1), commands)
  const choices = [...groups.builtin, ...groups.skill].filter(item => !item.disabled)
  const active = choices.find(item => item.name === selectedCommand) ?? choices[0]
  const sourceList = useRef<HTMLDivElement>(null)

  const navigate = (next: number | null) => {
    if (next === id) return
    window.location.hash = next === null ? '#ask' : `#ask/${next}`
  }
  const refreshTitles = async () => setTitles((await request<{ items: Title[] }>('/qa/conversations')).items)
  // 턴이나 압축이 끝나면 문맥 표시와 압축 기록을 다시 읽는다.
  const refreshContextUsage = (cid: number) => request<ContextValue>(`/qa/conversations/${cid}/context`)
    .then(value => { if (routeId() === cid) setContext(value) }).catch(() => {})
  const refreshContext = (cid: number) => {
    void refreshContextUsage(cid)
    void request<Conversation>(`/qa/conversations/${cid}`).then(value => setConversation(current => current?.id === cid ? { ...current, compactions: value.compactions } : current)).catch(() => {})
  }
  const refreshAfterModelChange = () => {
    const cid = routeId()
    if (cid === null) return
    setContext(null)
    return refreshContextUsage(cid)
  }

  useEffect(() => {
    const sync = () => setId(routeId())
    window.addEventListener('hashchange', sync)
    return () => window.removeEventListener('hashchange', sync)
  }, [])

  useEffect(() => {
    const abort = new AbortController()
    const load = async () => {
      setLoading(true); setError('')
      try {
        setContext(null)
        const [list, settings, value, measured] = await Promise.all([
          request<{ items: Title[] }>('/qa/conversations', undefined, abort.signal),
          request<{ trace: { enabled: boolean }; running_turn_id: number | null }>('/qa/settings', undefined, abort.signal),
          id === null ? Promise.resolve(null) : request<Conversation>(`/qa/conversations/${id}`, undefined, abort.signal),
          id === null ? Promise.resolve(null) : request<ContextValue>(`/qa/conversations/${id}/context`, undefined, abort.signal).catch(() => null),
        ])
        if (abort.signal.aborted) return
        // 실행 중인 턴은 이 대화의 턴 목록에서 찾는다. 다른 대화의 실행은 따라가지 않는다.
        setTitles(list.items); setTraceEnabled(settings.trace.enabled); setRunningId(null)
        setConversation(value); setContext(measured); setSelection(initialSelection(value?.turns.filter(t => t.status === 'done').at(-1)))
        setSourcesOpen(false)
        setAgentSelection(null)
        const resume = resumeOnMount.current
        resumeOnMount.current = false
        if (resume && id === null && settings.running_turn_id !== null) {
          const turn = await request<Turn>(`/qa/turns/${settings.running_turn_id}`, undefined, abort.signal)
          if (!abort.signal.aborted) window.location.hash = `#ask/${turn.conversation_id}`
        }
      } catch (e) {
        if (!abort.signal.aborted) { setConversation(null); setSelection(null); setError(String(e instanceof Error ? e.message : '대화를 읽지 못했습니다.')) }
      } finally { if (!abort.signal.aborted) setLoading(false) }
    }
    void load()
    return () => abort.abort()
  }, [id])

  useEffect(() => {
    const tid = runningId ?? running?.id
    if (!tid) return
    const abort = new AbortController()
    let stream: EventSource | null = null
    let pollTimer: number | undefined
    let retryTimer: number | undefined
    let seq = 0
    let finished = false
    let polling = false
    const merge = (left: QaEvent[], right: QaEvent[]) => [...new Map([...left, ...right].map(e => [e.seq, e])).values()].sort((a, b) => a.seq - b.seq)
    const update = (turn: Turn) => {
      if (abort.signal.aborted) return
      for (const event of turn.events ?? []) seq = Math.max(seq, event.seq)
      setConversation(current => current?.id === turn.conversation_id ? { ...current, turns: current.turns.map(t => t.id === turn.id ? { ...turn, events: turn.status === 'running' ? merge(t.events ?? t.process.events ?? [], turn.events ?? []) : turn.process.events ?? turn.events ?? [] } : t) } : current)
      if (turn.status !== 'running') {
        finished = true; stream?.close(); clearTimeout(pollTimer); clearTimeout(retryTimer)
        setRunningId(null)
        void refreshTitles().catch(() => {})
        refreshContext(turn.conversation_id)
      }
    }
    const read = async () => {
      try {
        const turn = await request<Turn>(`/qa/turns/${tid}?after=${seq}`, undefined, abort.signal)
        update(turn)
      } catch (e) {
        if (abort.signal.aborted) return
        if (e instanceof HttpError && e.status === 404) {
          finished = true; stream?.close(); clearTimeout(pollTimer); clearTimeout(retryTimer); setRunningId(null)
          if (running?.id === tid) { setConversation(null); setSelection(null); window.location.hash = '#ask' }
          void refreshTitles().catch(() => {})
        } else setError('진행 상태를 읽지 못했습니다. 연결을 확인하세요. 자동으로 다시 확인합니다.')
      }
    }
    const poll = async () => { await read(); if (!finished && !abort.signal.aborted && polling) pollTimer = window.setTimeout(() => void poll(), 1000) }
    const connect = () => {
      if (finished || abort.signal.aborted) return
      stream?.close()
      stream = new EventSource(`/api/qa/turns/${tid}/events?after=${seq}`)
      stream.onopen = () => {
        if (finished || abort.signal.aborted) return
        setTransport({ id: tid, label: 'SSE 연결됨' })
        polling = false; clearTimeout(pollTimer); clearTimeout(retryTimer)
      }
      stream.onmessage = message => {
        if (abort.signal.aborted) return
        let event: QaEvent
        try { event = JSON.parse(message.data) as QaEvent } catch { return }
        if (event.seq <= seq) return
        seq = event.seq
        if (event.type === 'end') { stream?.close(); clearTimeout(pollTimer); clearTimeout(retryTimer); polling = true; void poll(); return }
        setConversation(current => current && ({ ...current, turns: current.turns.map(t => t.id === tid ? { ...t, events: merge(t.events ?? t.process.events ?? [], [event]), ...(event.type === 'stage' ? { stage: event.node } : {}) } : t) }))
      }
      stream.onerror = () => {
        stream?.close()
        if (finished || abort.signal.aborted) return
        setTransport({ id: tid, label: '폴링 · SSE 재연결 대기' })
        if (!polling) { polling = true; void poll() }
        clearTimeout(retryTimer)
        retryTimer = window.setTimeout(connect, 10000)
      }
    }
    // Read once for live metadata and a consistent cursor, then stream only new events.
    void read().then(connect)
    return () => { abort.abort(); stream?.close(); clearTimeout(pollTimer); clearTimeout(retryTimer) }
  }, [runningId, running?.id, id])

  useEffect(() => {
    if (image && !imageDialog.current?.open) imageDialog.current?.showModal()
    if (!image && imageDialog.current?.open) imageDialog.current.close()
  }, [image])

  const select = (turn: Turn, citation: Citation, mail?: Mail, reveal = true, seq?: number) => {
    const own = citation.mail ? new Set<number>() : ownMails(turn.citations)
    const first = mails(citation).find(m => !m.gone && !own.has(m.mail_id)) ?? mails(citation).find(m => !m.gone)
    setSelection({ turnId: turn.id, number: citation.number, mail: mail ?? first ?? null, excerpt: citation.excerpts.find(e => e.seq === seq) ?? citation.excerpts[0] })
    if (reveal) {
      setAgentSelection(null)
      setSourcesOpen(true)
    }
    window.setTimeout(() => sourceList.current?.querySelector(`[data-citation="${citation.number}"]`)?.scrollIntoView({ block: 'nearest' }), 0)
  }
  const dismissMenu = () => {
    setDismissed(true)
    setHelpOpen(false)
  }
  const clearInput = () => {
    setInput({ chip: null, text: '' })
    setSelectedCommand(null)
    dismissMenu()
  }
  const changeConversation = (next: number | null) => {
    clearInput()
    setContextOpen(false)
    setAgentSelection(null)
    if (next === null) {
      setConversation(null)
      setSelection(null)
      setSourcesOpen(false)
    }
    navigate(next)
  }
  const focusComposer = () => {
    requestAnimationFrame(() => {
      const field = composer.current?.querySelector('textarea')
      field?.focus()
      if (field) field.setSelectionRange(field.value.length, field.value.length)
    })
  }
  const pickCommand = (item: CommandItem, rest = '') => {
    if (item.disabled) return
    if (item.kind === 'builtin' && !item.takesArgument) {
      void runBuiltin(item.name, rest)
      return
    }
    setInput({ chip: item, text: rest })
    dismissMenu()
    focusComposer()
  }
  const changeDraft = (text: string) => {
    const command = !chip && /^\/[^\s]+\s/.test(text) ? leadingCommand(text, commands) : null
    if (command && !command.item.disabled) {
      pickCommand(command.item, command.rest)
      return
    }
    setInput({ chip, text })
    setHelpOpen(false)
    setDismissed(false)
    setInCommand(true)
    setSelectedCommand(null)
  }
  const removeChip = () => {
    setInput({ chip: null, text: draft })
    dismissMenu()
  }
  const commandKeys = (event: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    const { key, currentTarget: field } = event
    if (key === 'Backspace' && chip && field.selectionStart === 0 && field.selectionEnd === 0) {
      event.preventDefault()
      removeChip()
      return
    }
    if (!menuOpen) return
    if (key === 'Escape') {
      event.preventDefault()
      dismissMenu()
    } else if (key === 'Enter' || key === 'Tab') {
      event.preventDefault()
      if (active) pickCommand(active)
    } else if ((key === 'ArrowDown' || key === 'ArrowUp') && active) {
      event.preventDefault()
      const next = (choices.indexOf(active) + (key === 'ArrowDown' ? 1 : -1) + choices.length) % choices.length
      setSelectedCommand(choices[next].name)
    }
  }
  const submit = async () => {
    if (tooLong) return
    const command = leadingCommand(question, commands)
    if (command?.item.kind === 'builtin') {
      await runBuiltin(command.item.name, command.rest)
      return
    }
    if (submitting.current || busy || !question.trim()) return
    submitting.current = true; setSending(true); setError('')
    try {
      const ids = await request<{ conversation_id: number; turn_id: number }>('/qa/ask', { conversation_id: id, question })
      clearInput(); setRunningId(ids.turn_id)
      if (ids.conversation_id !== id) navigate(ids.conversation_id)
      else {
        const value = await request<Conversation>(`/qa/conversations/${ids.conversation_id}`)
        setConversation(value)
      }
      void refreshTitles().catch(() => {})
    } catch (e) { setError(e instanceof Error ? e.message : '질문을 보내지 못했습니다.') }
    finally { submitting.current = false; setSending(false) }
  }
  const control = async (turn: Turn, action: 'stop' | 'retry') => {
    if (submitting.current) return
    submitting.current = true; setError('')
    try {
      if (action === 'stop') {
        const value = await request<Turn>(`/qa/turns/${turn.id}/stop`, {})
        setRunningId(null)
        setConversation(current => current && ({ ...current, turns: current.turns.map(t => t.id === value.id ? value : t) }))
      } else {
        const ids = await request<{ turn_id: number }>(`/qa/turns/${turn.id}/retry`, {})
        setConversation(current => current && ({ ...current, turns: current.turns.map(t => t.id === turn.id ? { ...t, status: 'running', stage: 'queued', failure: null, error: null, answer_md: null, answer_units: [], citations: [], events: [], process: {} } : t) }))
        setRunningId(ids.turn_id)
      }
      void refreshTitles().catch(() => {})
    } catch (e) { setError(e instanceof Error ? e.message : '요청을 처리하지 못했습니다.') }
    finally { submitting.current = false }
  }
  const compact = async (instructions: string) => {
    if (id === null || submitting.current) return
    const cid = id
    submitting.current = true; setError('')
    try {
      await request(`/qa/conversations/${cid}/compact`, { instructions })
      setCompacting({ cid, started: Date.now() })
    } catch (e) {
      setError(e instanceof HttpError && e.status === 409 ? '실행 중인 질문이 있어 지금은 압축할 수 없습니다.' : e instanceof HttpError && e.message === 'too_small' ? '압축할 만큼 대화가 길지 않습니다.' : e instanceof Error ? e.message : '대화를 압축하지 못했습니다.')
    } finally { submitting.current = false }
  }
  const stopCompaction = async (cid: number) => {
    try { await request(`/qa/conversations/${cid}/compact/stop`, {}) } catch (e) { setError(e instanceof Error ? e.message : '압축을 중지하지 못했습니다.') }
  }
  // 압축 진행은 턴 사건과 같은 SSE로 받는다. 끊기면 1초 뒤 이어 받고, 열 번 실패하면 기다리지 않는다.
  useEffect(() => {
    if (!compacting) return
    const { cid } = compacting
    let stream: EventSource | null = null
    let timer: number | undefined
    let done = false
    let seq = 0
    let failures = 0
    const finish = (status?: string) => {
      if (done) return
      done = true; stream?.close(); clearTimeout(timer); setCompacting(null)
      if (status === 'failed') setError('대화를 압축하지 못했습니다. 잠시 뒤 다시 시도하세요.')
      refreshContext(cid)
    }
    const connect = () => {
      if (done) return
      stream = new EventSource(`/api/qa/conversations/${cid}/compact/events?after=${seq}`)
      stream.onmessage = message => {
        let event: QaEvent
        try { event = JSON.parse(message.data) as QaEvent } catch { return }
        if (event.seq <= seq) return
        seq = event.seq; failures = 0
        if (event.type === 'compact_end' || event.type === 'end') finish(event.status)
      }
      stream.onerror = () => { stream?.close(); if (!done) { failures += 1; if (failures >= 10) finish(); else timer = window.setTimeout(connect, 1000) } }
    }
    connect()
    return () => { done = true; stream?.close(); clearTimeout(timer) }
    // refreshContext는 상태 설정 함수만 쓴다.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [compacting])
  const remove = async (cid: number) => {
    try {
      await request(`/qa/conversations/${cid}`, undefined, undefined, 'DELETE')
      if (cid === id) { setConversation(null); setSelection(null); setRunningId(null); navigate(null) }
      await refreshTitles()
    } catch (e) { setError(e instanceof Error ? e.message : '대화를 삭제하지 못했습니다.') }
  }
  const openImage = (turn: Turn, url: string, alt: string, mid: number) => {
    const citation = byMailFirst(turn.citations).find(c => mails(c).some(m => m.mail_id === mid && !m.gone))
    if (!citation) return
    select(turn, citation, mails(citation).find(m => m.mail_id === mid))
    setImage({ url, alt })
  }
  useEffect(() => {
    const close = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || imageDialog.current?.open) return
      setSourcesOpen(false)
      if (agentSelection && !isMobile) {
        setAgentSelection(null)
        agentTrigger.current?.focus()
      }
    }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [agentSelection, isMobile])
  const excerpt = selection?.excerpt
  const selectedMail = selection?.mail && !selection.mail.gone ? selection.mail : null
  const viewerHref = selectedMail ? `/mail/${selectedMail.mail_id}${excerpt?.attachment_id ? `/attachment/${excerpt.attachment_id}` : ''}#${new URLSearchParams({ ...(noFind(excerpt) ? {} : { find: excerpt?.text ?? '', ...(excerpt?.fallback ? { fallback: excerpt.fallback } : {}) }), ...(excerpt?.blob_hash ? { file: excerpt.blob_hash } : {}) })}` : ''

  const own = ownMails(selectedTurn?.citations ?? [])
  const sourcePanel = (      <section className="qa-sources" aria-label="출처 영역">
        <div className="qa-source-header"><h3>출처 {selectedTurn?.citations.length ?? 0}개</h3><Button variant="ghost" onClick={() => setSourcesOpen(false)}>닫기</Button></div>
        <section className="qa-source-list" aria-label="출처 목록"><div className="qa-source-scroll" ref={sourceList}>{!selectedTurn?.citations.length ? <p className="muted">출처 없음</p> : selectedTurn.citations.map(citation => <div className="qa-citation-group" key={citation.number} data-citation={citation.number}>
          {citation.query?.tool === 'calculate' ? <div className="qa-query"><strong>출처 {citation.number} · 계산</strong><p>계산: {citation.query.expression} = {citation.query.result}{citation.query.sources?.length ? ` (근거 ${citation.query.sources.map(n => `[${n}]`).join('')})` : ''}</p></div> : citation.query && <div className="qa-query"><strong>출처 {citation.number} · {citation.query.label ?? '조회 조건'}</strong>{citation.query.tool === 'sh' && citation.query.result !== undefined ? <pre>{citation.query.result}</pre> : <p>{citation.query.count ?? citation.query.mails.length}통</p>}{citation.query.conditions && <pre>{JSON.stringify(citation.query.conditions, null, 2)}</pre>}{citation.query.mailbox_filter != null && <a href={mailboxHref(citation.query.mailbox_filter)}>메일함에서 모두 보기</a>}</div>}
          {(() => {
            const all = mails(citation)
            // 조회 조건 출처: 따로 번호가 있는 메일은 빼고, 그런 메일이 있으면(답이 목록에서 메일을 골라 인용함) 나머지는 접는다.
            const rest = citation.mail ? all : all.filter(m => !own.has(m.mail_id))
            const rows = rest.map(mail => mail.gone ? <p className="qa-gone" key={mail.mail_id}>출처 {citation.number}: 더 이상 접근할 수 없는 출처</p> : <button type="button" key={mail.mail_id} className={`qa-mail-row${selection?.number === citation.number && selectedMail?.mail_id === mail.mail_id ? ' selected' : ''}`} aria-label={`출처 ${citation.number}: ${mail.subject || '(제목 없음)'}`} aria-pressed={selection?.number === citation.number && selectedMail?.mail_id === mail.mail_id} onClick={() => select(selectedTurn, citation, mail)}>
              <MailListContent sender={mail.sender_name || mail.sender_address || '(보낸 사람 없음)'} senderTitle={[mail.sender_name, mail.sender_address].filter(Boolean).join(' · ')} subject={mail.subject ?? null} date={mail.date ?? null} preview={`[${citation.number}] ${mail.summary || citation.excerpts[0]?.fallback || ''}`} fallback={!mail.summary} hasAttachments={mail.has_attachment} />
            </button>)
            if (rest.length === all.length || !rest.length) return rows
            const opened = selection?.number === citation.number && rest.some(m => m.mail_id === selectedMail?.mail_id)
            return <details className="qa-query-rest" open={opened || undefined}><summary>조회된 나머지 메일 {rest.length}통 (출처로 따로 보이는 {all.length - rest.length}통 제외)</summary>{rows}</details>
          })()}
          {citation.mail && !citation.mail.gone && citation.excerpts.filter(imageAnswer).map(e => <figure className="qa-image-answer" key={e.seq}><img src={`/api/mails/${citation.mail?.mail_id}/images/${e.blob_hash}`} alt="" /><figcaption>이미지 확인: {e.text}</figcaption></figure>)}
        </div>)}</div></section>
        <section className="qa-viewer" aria-label="출처 메일"><div className="qa-viewer-toolbar">{selectedMail && <a href={viewerHref} target="_blank" rel="noreferrer">새 창에서 열기</a>}</div><div className="qa-viewer-scroll">
          {selectedMail && excerpt?.text && !imageAnswer(excerpt) && <blockquote className="muted whitespace-pre-wrap break-words px-3 py-2 text-sm">{excerpt.text}</blockquote>}
          {selectedMail ? <ViewerContent key={selectedMail.mail_id} mailId={selectedMail.mail_id} embedded highlight={excerpt ? (noFind(excerpt) ? { text: '', fallback: '', attachmentId: excerpt.attachment_id, blobHash: excerpt.blob_hash } : { text: excerpt.text, fallback: excerpt.fallback, attachmentId: excerpt.attachment_id, blobHash: excerpt.blob_hash }) : undefined} onSelect={mid => setSelection(current => current && ({ ...current, mail: { mail_id: mid, gone: false }, excerpt: undefined }))} /> : <p className="muted">목록에서 메일을 선택하면 여기에서 읽을 수 있습니다.</p>}</div></section>
      </section>)
  const rename = async (cid: number, title: string) => {
    try { await request(`/qa/conversations/${cid}`, { title }, undefined, 'PATCH'); await refreshTitles(); setConversation(value => value?.id === cid ? { ...value, title } : value) }
    catch (e) { setError(e instanceof Error ? e.message : '이름을 바꾸지 못했습니다.'); throw e }
  }
  // 실행 중에는 메인 호출이 끝날 때마다 오는 context 사건으로 표시를 갱신한다.
  const live = running ? (running.events ?? []).filter(e => e.type === 'context' && typeof e.tokens === 'number').at(-1) : undefined
  const contextLimit = live?.limit ?? context?.limit
  const shownContext: ContextValue | null = live && typeof live.tokens === 'number' && contextLimit
    ? { ...(context ?? {}), tokens: live.tokens, limit: contextLimit, threshold: live.threshold ?? context?.threshold ?? contextLimit, estimated: !!live.estimated }
    : context
  const runBuiltin = async (name: string, argument: string): Promise<void> => {
    if (commands.find(item => item.name === name)?.disabled) return
    clearInput()
    setError('')
    switch (name) {
      case 'new':
      case 'clear':
        changeConversation(null)
        break
      case 'compact':
        await compact(argument.slice(0, 500))
        break
      case 'context':
        if (shownContext) setContextOpen(true)
        else setError('문맥 내역을 읽지 못했습니다.')
        break
      case 'model':
        setModelOpen(true)
        break
      case 'rename': {
        if (id === null) break
        const title = argument.trim().slice(0, 100)
        if (!title) setError('새 이름을 함께 적어 주세요')
        else await rename(id, title).catch(() => {})
        break
      }
      case 'help':
        setHelpOpen(true)
        focusComposer()
        break
    }
  }
  // 사이 압축(수동)은 압축 시각 직전에 시작한 턴 뒤에 둔다. 턴 중간 압축은 그 턴의 과정 안에 둔다.
  const turns = conversation?.turns ?? []
  const inspected = turns.find(t => t.id === inspection?.id)
  const agentTurn = turns.find(turn => turn.id === agentSelection?.turnId)
  const activity = agentTurn && agentSelection
    ? agentActivity(agentSelection.seq, agentTurn.status, agentTurn.process, agentTurn.events)
    : undefined
  const restoreAgentFocus = () => agentTrigger.current?.focus()
  const closeAgent = () => {
    setAgentSelection(null)
    if (!isMobile) restoreAgentFocus()
  }
  const agentPanel = activity && <AgentActivityPanel activity={activity} mobile={isMobile}
    traceTurn={developer && agentTurn?.error !== 'source_gone' ? agentTurn?.id : undefined}
    onClose={closeAgent} restoreFocus={restoreAgentFocus} />
  const between = (conversation?.compactions ?? []).filter(c => c.turn_id === null && c.after !== null)
  const placed = (index: number) => between.filter(c => turns.findLastIndex(t => Date.parse(t.started_at) <= Date.parse(c.created_at)) === index).map(c => <CompactionMarker key={`c${c.id}`} trigger={c.trigger} before={c.before} after={c.after ?? 0} summary={c.summary} />)
  const changeSidebar = (open: boolean) => {
    if (open && !developer && !isMobile) { setSourcesOpen(false); setAgentSelection(null) }
    setSidebarOpen(open); try { localStorage.setItem('mailmgr.qa.sidebar', open ? 'open' : 'closed') } catch { /* restricted storage */ } }
  return <section className="qa-screen" data-mode={developer ? 'developer' : 'reader'} aria-label="질문 대화">
    {developer && inspection && inspected && <CallPanel key={inspected.id} id={inspected.id} events={inspected.events ?? inspected.process.events ?? []}
      running={inspected.status === 'running'} sourceGone={inspected.error === 'source_gone'} failure={inspected.failure} seq={inspection.seq} trigger={inspection.trigger} onClose={() => setInspection(undefined)} />}
    <SidebarProvider open={sidebarOpen && (developer || isMobile || (!sourcesOpen && !agentPanel))} onOpenChange={changeSidebar} className="qa-sidebar-provider min-h-0">
      <ConversationSidebar titles={titles} current={id} traceEnabled={developer && traceEnabled} navigate={changeConversation} rename={rename} remove={remove} />
      <div className="qa-workspace">
        <header className="qa-toolbar"><SidebarTrigger aria-label="이전 대화" /><h3>{conversation?.title ?? '새 대화'}</h3><QaModeSwitch compact /></header>
        {error && <p className="qa-error" role="alert">{error}</p>}
        <ResizablePanelGroup orientation="horizontal" className="qa-layout" onLayoutChanged={(layout, meta) => {
          if (!meta.isUserInteraction || !layout.sources) return
          setSourceWidth(layout.sources)
          try { localStorage.setItem(SOURCE_WIDTH_KEY, String(layout.sources)) } catch { /* 현재 화면에서만 유지 */ }
        }}>
          <ResizablePanel id="chat" defaultSize={sourcesOpen ? (100 - sourceWidth) + '%' : '55%'} minSize={!developer && sourcesOpen && !isMobile ? '480px' : '30%'}><section className="qa-conversation" aria-label="현재 대화">
            <ChatContainerRoot followInstantly={!developer} className="qa-history" key={id ?? 'new'}><ChatContainerContent className="qa-chat-content">
              {loading ? <p>대화를 읽고 있습니다.</p> : !conversation?.turns.length ? (
                <div className="qa-empty">
                  <Sparkles size={34} />
                  <h3>메일에 대해 질문해 보세요.</h3>
                  <div className="qa-examples">
                    {[
                      { icon: CalendarDays, text: '이번 주 회의 일정을 정리해 줘' },
                      { icon: ListChecks, text: '최근 메일에서 내가 할 일을 찾아줘' },
                      { icon: MessagesSquare, text: '오늘 오간 메일의 핵심을 요약해 줘' },
                    ].map(({ icon: Icon, text }) => (
                      <button key={text} disabled={!!question || busy} onClick={() => { changeDraft(text); focusComposer() }}>
                        <Icon size={18} />{text}
                      </button>
                    ))}
                  </div>
                </div>
              ) : <>{placed(-1)}{conversation.turns.map((turn, i) => {
                const segments = answerSegments(turn.answer_md ?? '', turn.answer_units ?? [])
                const events = turn.events ?? turn.process.events ?? []
                const inspect = (trigger: HTMLElement, seq?: number) => setInspection({ id: turn.id, trigger, seq })
                const preview = !developer && turn.status === 'running' ? latestDraft(events) : undefined
                const shownInPlace = segments.some(s => !s.verified)
                return <Fragment key={turn.id}><article className="qa-turn">
                <Message className="justify-end"><MessageContent className="qa-question"><QuestionText text={turn.question} items={commands} /></MessageContent></Message>
                <Collapsible key={developer ? 'debug' : 'reader'} defaultOpen={developer} className="qa-process-collapse" onOpenChange={open => {
                  if (!open && agentSelection?.turnId === turn.id) setAgentSelection(null)
                }}>
                  <CollapsibleTrigger className="group qa-process-trigger">
                    <ChevronDown className="size-3.5 transition-transform group-data-[state=closed]:-rotate-90" aria-hidden />
                    실행 과정
                    {!developer && turn.status === 'done' && <span className="qa-summary"> · {seconds(turn)}초 · 출처 {turn.citations.length}개</span>}
                  </CollapsibleTrigger>
                  <CollapsibleContent forceMount={developer || undefined} className="qa-process-content">
                    {developer && <TurnInspector id={turn.id} events={events} onInspect={inspect} failure={turn.failure}
                      connection={turn.status === 'running' ? (transport?.id === turn.id ? transport.label : '연결 중') : undefined}
                      truncated={turn.truncated || turn.process.truncated} />}
                    <ProcessView turn={turn} onInspect={developer && turn.error !== 'source_gone' ? inspect : undefined} traceEnabled={developer && traceEnabled} answer={turn.answer_md}
                      compactions={(conversation.compactions ?? []).filter(c => c.turn_id === turn.id)}
                      onOpenAgent={(seq, trigger) => { agentTrigger.current = trigger; setSourcesOpen(false); setAgentSelection({ turnId: turn.id, seq }) }} />
                  </CollapsibleContent>
                  {turn.status === 'running' && <RunningLine turn={turn} activity={developer ? undefined : readerActivity(events)} />}
                </Collapsible>
                {(preview || turn.status === 'done') && <section className={preview ? 'qa-preview' : 'qa-final'} aria-labelledby={!preview || preview.isDraft ? `qa-final-${turn.id}` : undefined}>
                  {(!preview || preview.isDraft) && <h4 id={`qa-final-${turn.id}`} className="qa-final-title">{preview ? '초안 · 근거 확인 전' : '최종 답변'}</h4>}
                  {preview ? preview.isDraft ? <DraftPreview text={preview.text} /> : <div className="qa-assistant-text">{preview.text}</div> : <>
                    {segments.map((segment, n) => segment.verified ? <AnswerMarkdown key={n} text={segment.text} imageMailIds={turn.citations.flatMap(c => mails(c).filter(m => !m.gone).map(m => m.mail_id))} selected={selection?.turnId === turn.id ? selection.number : undefined} citationPreview={(n, seq) => { const c = turn.citations.find(c => c.number === n); return citationInfo(c, seq) }} onCitation={(number, seq) => { const citation = turn.citations.find(c => c.number === number); if (citation) select(turn, citation, undefined, true, seq) }} onImage={(url, alt, mid) => openImage(turn, url, alt, mid)} />
                      : <p key={n} className="qa-unverified">{segment.text}</p>)}
                  </>}
                </section>}
                {turn.status === 'done' ? <>
                  <div className="qa-notices">{turn.outcome === 'unknown' && <p>메일에서 근거를 찾지 못했습니다</p>}{turn.outcome === 'unknown' && searchedBeforeStart(turn.process.searched, startDate) && <p>가져오기 시작일({startDate}) 이전 메일은 숨겨져 있어 근거로 쓰지 않습니다. 설정 → 일반에서 시작일을 앞당기면 다시 찾을 수 있습니다.</p>}{turn.removed_count > 0 && !shownInPlace && <p>근거를 확인하지 못해 뺀 내용 {turn.removed_count}건</p>}{turn.not_found.map((text, n) => <p key={n}>확인하지 못한 것: {text}</p>)}{turn.notices.map((notice, n) => <p key={n}>{NOTICES[notice] ?? '일부 내용을 확인하지 못했습니다.'}</p>)}{turn.outcome === 'unknown' && !!turn.process.searched?.length && <div>찾아본 조건<ul>{turn.process.searched.map((c, n) => <li key={n}>{searchedText(c)}</li>)}</ul></div>}</div>
                  {/* 복사는 근거 확인을 통과한 문장(answer_md)만 넣는다. */}
                  <div className="qa-answer-actions"><Button variant="ghost" size="sm" onClick={() => { void navigator.clipboard.writeText((turn.answer_md ?? '').replace(/\[[^\]]*\]\(#cite-(\d+)(?:-\d+)?\)/g, '[$1]')).then(() => setError('답변을 복사했습니다.')).catch(() => setError('답변을 복사하지 못했습니다.')) }}>복사</Button><Button variant="ghost" size="sm" onClick={() => { setSelection(initialSelection(turn)); setAgentSelection(null); setSourcesOpen(true) }}>이 답변의 출처 {turn.citations.length}개</Button></div>
                </> : turn.status !== 'running' && <div role="status"><p>{turn.status === 'stopped' ? '중지됨' : failureText(turn)}</p>{i === conversation.turns.length - 1 && <Button variant="outline" disabled={busy} onClick={() => void control(turn, 'retry')}>다시 시도</Button>}</div>}
              </article>{placed(i)}</Fragment>
              })}</>}
              {compacting && compacting.cid === id && <CompactingLine started={compacting.started} />}
            </ChatContainerContent><ScrollButton aria-label="아래로" className={developer ? 'qa-scroll-bottom' : 'qa-scroll-bottom w-auto h-9 px-3'} /></ChatContainerRoot>
            <div className="qa-input">
              <div ref={composer} className="relative" onBlur={event => {
                if (menuOpen && !event.currentTarget.contains(event.relatedTarget)) dismissMenu()
              }}>
                {menuOpen && <SlashMenu groups={groups} active={active?.name} onPick={pickCommand} />}
                <label htmlFor="qa-question" className="sr-only">질문 입력</label>
                <PromptInput value={draft} onValueChange={changeDraft} onSubmit={() => void submit()} maxHeight={192} isLoading={busy}>
                  <PromptInputTextarea id="qa-question" placeholder="메일에 대해 물어보세요"
                    aria-invalid={tooLong || undefined} aria-describedby={tooLong ? 'qa-question-limit' : undefined}
                    aria-controls={menuOpen ? SLASH_MENU_ID : undefined} aria-autocomplete="list"
                    aria-activedescendant={menuOpen && active ? optionId(active.name) : undefined}
                    onSelect={event => setInCommand(event.currentTarget.selectionStart > 0)}
                    onKeyDown={commandKeys}
                    startAdornment={chip && <CommandChip item={chip} onRemove={() => { removeChip(); focusComposer() }} />} />
                  <PromptInputActions className="justify-between gap-2 px-2 pb-1">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      {!question && !busy && <Button variant="ghost" size="icon" aria-label="명령과 스킬" title="명령과 스킬 (/)" onClick={() => {
                        if (menuOpen) dismissMenu()
                        else { setHelpOpen(true); focusComposer() }
                      }}><Slash /></Button>}
                      <MainModelPicker disabled={busy} onError={setError} open={modelOpen} onOpenChange={setModelOpen} onSaved={refreshAfterModelChange} />
                      {!!conversation?.turns.length && shownContext && <ContextBar developer={developer} value={shownContext} disabled={busy}
                        open={contextOpen} onOpenChange={setContextOpen} onCompact={instructions => void compact(instructions)} />}
                      {tooLong && <small id="qa-question-limit" className="text-destructive" role="alert">질문은 2,000자까지 보낼 수 있습니다.</small>}
                      {developer && busy && <small className="text-muted-foreground">실행 중에는 다음 질문을 보낼 수 없습니다.</small>}
                    </div>
                    {busy
                      ? <Button aria-label="중지" disabled={!running && compacting?.cid !== id} onClick={() => { if (running) void control(running, 'stop'); else if (compacting) void stopCompaction(compacting.cid) }}>{developer ? '중지' : <Square fill="currentColor" />}</Button>
                      : <Button aria-label="보내기" disabled={loading || tooLong || !question.trim()} onClick={() => void submit()}>{developer ? '보내기' : <ArrowUp />}</Button>}
                  </PromptInputActions>
                </PromptInput>
              </div>
            </div>
          </section></ResizablePanel>
          {sourcesOpen && !isMobile && <><ResizableHandle withHandle aria-label="출처 패널 너비 조절" /><ResizablePanel id="sources" defaultSize={sourceWidth + '%'} minSize={developer ? '25%' : '260px'}>{sourcePanel}</ResizablePanel></>}
          {agentPanel && !isMobile && <><ResizableHandle withHandle aria-label="서브에이전트 패널 너비 조절" /><ResizablePanel id="agent" defaultSize="40%" minSize="25%">{agentPanel}</ResizablePanel></>}
        </ResizablePanelGroup>
      </div>
    </SidebarProvider>
    <Sheet open={sourcesOpen && isMobile} onOpenChange={setSourcesOpen}><SheetContent portalContainer={portalContainer} className="qa-source-sheet w-full sm:max-w-none" showCloseButton={false} aria-describedby={undefined}><SheetTitle className="sr-only">출처 패널</SheetTitle>{sourcePanel}</SheetContent></Sheet>
    {isMobile && agentPanel}
    <dialog className="qa-image-dialog" ref={imageDialog} aria-label="내용 이미지 확대" onCancel={e => { e.preventDefault(); setImage(null) }} onClose={() => setImage(null)}>{image && <><button type="button" onClick={() => setImage(null)}>닫기</button><img src={image.url} alt={image.alt} /></>}</dialog>
  </section>
}
