import { useEffect, useRef, useState } from 'react'
import { HttpError, request } from './http.ts'
import { MailListContent } from './mail-list.tsx'
import { AnswerMarkdown } from './markdown.tsx'
import { ViewerContent } from './viewer.tsx'
import './ask.css'
import { QaRoot } from './components/qa-root'
import { usePortalContainer } from './components/qa-root'
import { SidebarProvider, SidebarTrigger } from './components/ui/sidebar'
import { Sheet, SheetContent, SheetTitle } from './components/ui/sheet'
import { ResizablePanelGroup, ResizablePanel, ResizableHandle } from './components/ui/resizable'
import { ChatContainerRoot, ChatContainerContent } from './components/prompt-kit/chat-container'
import { ScrollButton } from './components/prompt-kit/scroll-button'
import { PromptInput, PromptInputTextarea, PromptInputActions } from './components/prompt-kit/prompt-input'
import { MainModelPicker } from './qa-model-picker'
import { Message, MessageContent } from './components/prompt-kit/message'
import { Button } from './components/ui/button'
import { ConversationSidebar } from './qa-sidebar'
import { ProcessView, type QaEvent, type QaProcess } from './qa-process'
import { searchedBeforeStart, searchedText } from './lib/searched'
import { useIsMobile } from './hooks/use-mobile'

type Mail = { mail_id: number; gone: boolean; subject?: string; sender_name?: string | null; sender_address?: string | null; date?: string | null; summary?: string | null; has_attachment?: boolean }
type Excerpt = { seq?: number; text: string; fallback: string; part?: string; attachment_id: number | null; blob_hash: string | null }
// 이미지 모델의 답은 원문 글이 아니므로 뷰어 글 강조를 하지 않는다.
const imageAnswer = (excerpt?: Excerpt) => excerpt?.part === 'image_answer'
// 원문 글자가 아닌 근거(이미지 모델의 답, 첨부 이름)는 뷰어에서 글을 찾아 강조하지 않는다.
const noFind = (excerpt?: Excerpt) => imageAnswer(excerpt) || excerpt?.part === 'file_name'
type Citation = { number: number; kind: string; mail: Mail | null; excerpts: Excerpt[]; query: { tool?: string; expression?: string; result?: string; sources?: number[]; label?: string; count?: number; conditions?: Record<string, unknown>; mailbox_filter?: Record<string, string | string[] | number | boolean> | null; mails: Mail[] } | null }
type Process = QaProcess
type Tokens = { input: number; cached_input: number; output: number }
type Turn = { id: number; conversation_id: number; question: string; status: string; outcome: string | null; answer_md: string | null; citations: Citation[]; removed_count: number; not_found: string[]; notices: string[]; process: Process; events?: QaEvent[]; truncated?: boolean; stage?: string; elapsed_s?: number; started_at: string; finished_at: string | null; research_count: number; error: string | null; tokens?: Tokens }
type Conversation = { id: number; title: string; turns: Turn[] }
type Title = { id: number; title: string; running: boolean; updated_at: string }
type Selection = { turnId: number; number: number; mail: Mail | null; excerpt?: Excerpt }
const STAGES: Record<string, string> = { prepare: '질문 준비 중', agent: '질문 검토 중', tools: '근거 찾는 중', fallback: '찾은 근거 정리 중', verify: '근거 확인 중', finalize: '답변 정리 중', qa_main: '메인 에이전트', qa_semantic_search: '근거 찾기', qa_explore: '읽기·탐색', qa_verify: '근거 확인', qa_inquiry: '문의 판정', qa_compact: '대화 요약', qa_coverage: '답 점검' }
const NOTICES: Record<string, string> = { keyword_only: '의미 검색이 준비되지 않아 키워드 검색만 사용했습니다.', no_identity: '내 주소가 없어 나에게 온 메일과 미회신 여부를 확인할 수 없습니다.', limit_reached: '실행 한도에 도달해 지금까지 찾은 근거로 답했습니다.', inquiry_partial: '일부 메일의 문의 여부를 확인하지 못했습니다.' }
const ERRORS: Record<string, string> = { interrupted: '서버가 다시 시작되어 실행이 끊겼습니다.', tools_unsupported: '이 모델은 표준 도구 호출을 지원하지 않습니다. 설정에서 도구 호출 방식을 JSON으로 바꾸세요.', verify_failed: '근거 확인에 실패했습니다. 확인하지 않은 답변은 표시하지 않습니다.', internal: '질문 실행에 실패했습니다.', llm_unavailable: '모델 연결을 사용할 수 없습니다.', timeout: '실행 시간이 초과되었습니다.', rate_limited: '모델 요청 한도에 도달했습니다. 잠시 뒤 다시 시도하세요.', source_gone: '실행 중 출처 메일에 접근할 수 없게 되었습니다.' }
const routeId = () => Number(/^#ask\/(\d+)$/.exec(window.location.hash)?.[1]) || null
// 진행 중인 턴은 처음 받은 elapsed_s가 아니라 시작 시각에서 센다(2026-11-26 e2e: "0초"에 멈춰 보였다).
const seconds = (turn: Turn, now = Date.now()) => Math.floor(turn.status === 'running' ? Math.max(0, (now - Date.parse(turn.started_at)) / 1000) : turn.elapsed_s ?? Math.max(0, (Date.parse(turn.finished_at ?? new Date(now).toISOString()) - Date.parse(turn.started_at)) / 1000))
// 진행 줄은 새 사건이 없어도 1초마다 다시 그린다.
function RunningLine({ turn }: { turn: Turn }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => { const timer = window.setInterval(() => setNow(Date.now()), 1000); return () => window.clearInterval(timer) }, [])
  return <p className="qa-progress" role="status">{STAGES[turn.stage ?? 'prepare'] ?? '실행 중'} · {seconds(turn, now)}초</p>
}
const mails = (citation: Citation) => citation.mail ? [citation.mail] : citation.query?.mails ?? []
// 같은 메일은 출처 목록에 한 행만 보인다(질문 탭 설계 "출처"). 자기 번호가 있는 메일은 조회 조건 출처 아래에서 뺀다.
const ownMails = (citations: Citation[]) => new Set(citations.flatMap(c => c.mail ? [c.mail.mail_id] : []))
// 메일 자체를 가리키는 출처를 앞에 둔다. 조회 조건 출처가 앞번호여도 그 메일의 번호를 고른다.
const byMailFirst = (citations: Citation[]) => [...citations.filter(c => c.mail), ...citations.filter(c => !c.mail)]
const count = (value: number) => value.toLocaleString('ko-KR')
// 턴이 지금까지 쓴 모델 토큰 누적. 캐시에서 읽은 입력은 있을 때만 보인다.
const tokenText = (tokens: Tokens) => `토큰 입력 ${count(tokens.input)}${tokens.cached_input > 0 ? ` (캐시 ${count(tokens.cached_input)})` : ''} · 출력 ${count(tokens.output)}`
// 끝난 턴은 조용한 한 줄로 남긴다. 모두 0이면(토큰 기록 이전 턴, 모델을 부르기 전에 끝난 턴) 보이지 않는다.
const TokenLine = ({ tokens }: { tokens?: Tokens }) => tokens && tokens.input + tokens.output > 0 ? <p className="qa-tokens">{tokenText(tokens)}</p> : null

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

function AskContent() {
  const [id, setId] = useState(routeId)
  const [conversation, setConversation] = useState<Conversation | null>(null)
  const [titles, setTitles] = useState<Title[]>([])
  const [selection, setSelection] = useState<Selection | null>(null)
  const [draft, setDraft] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [sending, setSending] = useState(false)
  const submitting = useRef(false)
  const resumeOnMount = useRef(true)
  const [runningId, setRunningId] = useState<number | null>(null)
  const [traceEnabled, setTraceEnabled] = useState(false)
  const [sourcesOpen, setSourcesOpen] = useState(false)
  const [sidebarOpen, setSidebarOpen] = useState(() => { try { return localStorage.getItem('mailmgr.qa.sidebar') !== 'closed' } catch { return true } })
  const isMobile = useIsMobile()
  const portalContainer = usePortalContainer()
  const [image, setImage] = useState<{ url: string; alt: string } | null>(null)
  // 가져오기 시작일 이전 기간을 물었으면 근거가 없는 이유를 알린다.
  const [startDate, setStartDate] = useState<string | null>(null)
  useEffect(() => { void request<{ date: string | null }>('/settings/start-date').then((value) => setStartDate(value.date)).catch(() => {}) }, [])
  const imageDialog = useRef<HTMLDialogElement>(null)
  const selectedTurn = conversation?.turns.find(t => t.id === selection?.turnId)
  const running = conversation?.turns.find(t => t.status === 'running')
  const busy = sending || runningId !== null || !!running
  const sourceList = useRef<HTMLDivElement>(null)

  const navigate = (next: number | null) => {
    if (next === id) return
    window.location.hash = next === null ? '#ask' : `#ask/${next}`
  }
  const refreshTitles = async () => setTitles((await request<{ items: Title[] }>('/qa/conversations')).items)

  useEffect(() => {
    const sync = () => setId(routeId())
    window.addEventListener('hashchange', sync)
    return () => window.removeEventListener('hashchange', sync)
  }, [])

  useEffect(() => {
    const abort = new AbortController()
    const load = async () => {
      setLoading(true); setError(''); setDraft('')
      try {
        const [list, settings, value] = await Promise.all([
          request<{ items: Title[] }>('/qa/conversations', undefined, abort.signal),
          request<{ trace: { enabled: boolean }; running_turn_id: number | null }>('/qa/settings', undefined, abort.signal),
          id === null ? Promise.resolve(null) : request<Conversation>(`/qa/conversations/${id}`, undefined, abort.signal),
        ])
        if (abort.signal.aborted) return
        setTitles(list.items); setTraceEnabled(settings.trace.enabled); setRunningId(settings.running_turn_id)
        setConversation(value); setSelection(initialSelection(value?.turns.filter(t => t.status === 'done').at(-1)))
        setSourcesOpen(false)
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
      stream.onopen = () => { polling = false; clearTimeout(pollTimer); clearTimeout(retryTimer) }
      stream.onmessage = message => {
        if (abort.signal.aborted) return
        let event: QaEvent
        try { event = JSON.parse(message.data) as QaEvent } catch { return }
        if (event.seq <= seq) return
        seq = event.seq
        if (event.type === 'end') { stream?.close(); clearTimeout(pollTimer); clearTimeout(retryTimer); polling = true; void poll(); return }
        setConversation(current => current && ({ ...current, turns: current.turns.map(t => t.id === tid ? { ...t, events: merge(t.events ?? t.process.events ?? [], [event]), ...(event.type === 'stage' ? { stage: event.node } : {}), ...(event.type === 'tokens' ? { tokens: { input: event.input ?? 0, cached_input: event.cached_input ?? 0, output: event.output ?? 0 } } : {}) } : t) }))
      }
      stream.onerror = () => {
        stream?.close()
        if (finished || abort.signal.aborted) return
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
    if (reveal) setSourcesOpen(true)
    window.setTimeout(() => sourceList.current?.querySelector(`[data-citation="${citation.number}"]`)?.scrollIntoView({ block: 'nearest' }), 0)
  }
  const submit = async () => {
    if (submitting.current || busy || !draft.trim()) return
    submitting.current = true; setSending(true); setError('')
    try {
      const ids = await request<{ conversation_id: number; turn_id: number }>('/qa/ask', { conversation_id: id, question: draft })
      setDraft(''); setRunningId(ids.turn_id)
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
        setConversation(current => current && ({ ...current, turns: current.turns.map(t => t.id === turn.id ? { ...t, status: 'running', stage: 'prepare', answer_md: null, citations: [], tokens: undefined, events: [], process: {} } : t) }))
        setRunningId(ids.turn_id)
      }
      void refreshTitles().catch(() => {})
    } catch (e) { setError(e instanceof Error ? e.message : '요청을 처리하지 못했습니다.') }
    finally { submitting.current = false }
  }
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
    const close = (event: KeyboardEvent) => { if (event.key === 'Escape' && !imageDialog.current?.open) setSourcesOpen(false) }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [])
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
  const changeSidebar = (open: boolean) => { setSidebarOpen(open); try { localStorage.setItem('mailmgr.qa.sidebar', open ? 'open' : 'closed') } catch { /* restricted storage */ } }
  return <section className="qa-screen" aria-label="질문 대화">
    <SidebarProvider open={sidebarOpen} onOpenChange={changeSidebar} className="qa-sidebar-provider min-h-0">
      <ConversationSidebar titles={titles} current={id} traceEnabled={traceEnabled} navigate={next => { if (next === null) { setConversation(null); setSelection(null); setDraft(''); setSourcesOpen(false) } navigate(next) }} rename={rename} remove={remove} />
      <div className="qa-workspace">
        <header className="qa-toolbar"><SidebarTrigger aria-label="이전 대화" /><h3>{conversation?.title ?? '새 대화'}</h3></header>
        {error && <p className="qa-error" role="alert">{error}</p>}
        <ResizablePanelGroup orientation="horizontal" className="qa-layout">
          <ResizablePanel id="chat" defaultSize="55%" minSize="30%"><section className="qa-conversation" aria-label="현재 대화">
            <ChatContainerRoot className="qa-history" key={id ?? 'new'}><ChatContainerContent className="qa-chat-content">
              {loading ? <p>대화를 읽고 있습니다.</p> : !conversation?.turns.length ? <p className="qa-empty">메일에 대해 질문해 보세요.</p> : conversation.turns.map((turn, i) => <article className="qa-turn" key={turn.id}>
                <Message className="justify-end"><MessageContent className="qa-question">{turn.question}</MessageContent></Message>
                <ProcessView turn={turn} latest={i === conversation.turns.length - 1} traceEnabled={traceEnabled} tokenText={tokenText} answer={turn.answer_md} />
                {turn.status === 'running' ? <RunningLine turn={turn} /> : turn.status === 'done' ? <>
                  <AnswerMarkdown text={turn.answer_md ?? ''} imageMailIds={turn.citations.flatMap(c => mails(c).filter(m => !m.gone).map(m => m.mail_id))} selected={selection?.turnId === turn.id ? selection.number : undefined} citationPreview={(n, seq) => { const c = turn.citations.find(c => c.number === n); return { title: c?.mail?.subject ?? c?.query?.label ?? '출처', sender: c?.mail?.sender_name || c?.mail?.sender_address || '', description: (c?.excerpts.find(e => e.seq === seq) ?? c?.excerpts[0])?.text ?? '' } }} onCitation={(number, seq) => { const citation = turn.citations.find(c => c.number === number); if (citation) select(turn, citation, undefined, true, seq) }} onImage={(url, alt, mid) => openImage(turn, url, alt, mid)} />
                  <div className="qa-notices">{turn.outcome === 'unknown' && <p>메일에서 근거를 찾지 못했습니다</p>}{turn.outcome === 'unknown' && searchedBeforeStart(turn.process.searched, startDate) && <p>가져오기 시작일({startDate}) 이전 메일은 숨겨져 있어 근거로 쓰지 않습니다. 설정 → 일반에서 시작일을 앞당기면 다시 찾을 수 있습니다.</p>}{turn.removed_count > 0 && <p>근거를 확인하지 못해 뺀 내용 {turn.removed_count}건</p>}{turn.not_found.map((text, n) => <p key={n}>확인하지 못한 것: {text}</p>)}{turn.notices.map((notice, n) => <p key={n}>{NOTICES[notice] ?? '일부 내용을 확인하지 못했습니다.'}</p>)}{turn.outcome === 'unknown' && !!turn.process.searched?.length && <div>찾아본 조건<ul>{turn.process.searched.map((c, n) => <li key={n}>{searchedText(c)}</li>)}</ul></div>}</div><TokenLine tokens={turn.tokens} />
                  <div className="qa-answer-actions"><Button variant="ghost" size="sm" onClick={() => { void navigator.clipboard.writeText((turn.answer_md ?? '').replace(/\[[^\]]*\]\(#cite-(\d+)(?:-\d+)?\)/g, '[$1]')).then(() => setError('답변을 복사했습니다.')).catch(() => setError('답변을 복사하지 못했습니다.')) }}>복사</Button><Button variant="ghost" size="sm" onClick={() => { setSelection(initialSelection(turn)); setSourcesOpen(true) }}>이 답변의 출처 {turn.citations.length}개</Button></div>
                </> : <div role="status"><p>{turn.status === 'stopped' ? '중지됨' : ERRORS[turn.error ?? 'internal'] ?? '질문 실행에 실패했습니다.'}</p><TokenLine tokens={turn.tokens} />{i === conversation.turns.length - 1 && <Button variant="outline" disabled={busy} onClick={() => void control(turn, 'retry')}>다시 시도</Button>}</div>}
              </article>)}
            </ChatContainerContent><ScrollButton aria-label="아래로" className="qa-scroll-bottom" /></ChatContainerRoot>
            <div className="qa-input"><label htmlFor="qa-question" className="sr-only">질문 입력</label><PromptInput value={draft} onValueChange={setDraft} onSubmit={() => void submit()} maxHeight={192} isLoading={busy}>
              <PromptInputTextarea id="qa-question" maxLength={2000} placeholder="메일에 대해 물어보세요" />
              <PromptInputActions className="justify-between gap-2 px-2 pb-1"><div className="flex min-w-0 items-center gap-2"><MainModelPicker disabled={busy} onError={setError} /><small className="text-muted-foreground tabular-nums">남은 글자 {2000 - draft.length}자{busy && ' · 실행 중에는 다음 질문을 보낼 수 없습니다.'}</small></div>{busy ? <Button aria-label="중지" disabled={!running} onClick={() => running && void control(running, 'stop')}>중지</Button> : <Button aria-label="보내기" disabled={loading || !draft.trim()} onClick={() => void submit()}>보내기</Button>}</PromptInputActions>
            </PromptInput></div>
          </section></ResizablePanel>
          {sourcesOpen && !isMobile && <><ResizableHandle withHandle aria-label="출처 패널 너비 조절" /><ResizablePanel id="sources" defaultSize="45%" minSize="25%">{sourcePanel}</ResizablePanel></>}
        </ResizablePanelGroup>
      </div>
    </SidebarProvider>
    <Sheet open={sourcesOpen && isMobile} onOpenChange={setSourcesOpen}><SheetContent portalContainer={portalContainer} className="qa-source-sheet w-full sm:max-w-none" showCloseButton={false} aria-describedby={undefined}><SheetTitle className="sr-only">출처 패널</SheetTitle>{sourcePanel}</SheetContent></Sheet>
    <dialog className="qa-image-dialog" ref={imageDialog} aria-label="내용 이미지 확대" onCancel={e => { e.preventDefault(); setImage(null) }} onClose={() => setImage(null)}>{image && <><button type="button" onClick={() => setImage(null)}>닫기</button><img src={image.url} alt={image.alt} /></>}</dialog>
  </section>
}
