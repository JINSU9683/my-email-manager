import { useEffect, useRef, useState } from 'react'
import { HttpError, request } from './http.ts'
import { MailListContent } from './mail-list.tsx'
import { AnswerMarkdown } from './markdown.tsx'
import { ViewerContent } from './viewer.tsx'
import './ask.css'
import { QaRoot } from './components/qa-root'
import { ThemeToggle } from './components/theme-toggle'

type Mail = { mail_id: number; gone: boolean; subject?: string; sender_name?: string | null; sender_address?: string | null; date?: string | null; summary?: string | null; has_attachment?: boolean }
type Excerpt = { seq?: number; text: string; fallback: string; part?: string; attachment_id: number | null; blob_hash: string | null }
// 이미지 모델의 답은 원문 글이 아니므로 뷰어 글 강조를 하지 않는다.
const imageAnswer = (excerpt?: Excerpt) => excerpt?.part === 'image_answer'
// 원문 글자가 아닌 근거(이미지 모델의 답, 첨부 이름)는 뷰어에서 글을 찾아 강조하지 않는다.
const noFind = (excerpt?: Excerpt) => imageAnswer(excerpt) || excerpt?.part === 'file_name'
type Citation = { number: number; kind: string; mail: Mail | null; excerpts: Excerpt[]; query: { tool?: string; expression?: string; result?: string; sources?: number[]; label?: string; count?: number; conditions?: Record<string, unknown>; mailbox_filter?: Record<string, string | string[] | number | boolean> | null; mails: Mail[] } | null }
type Step = { stage?: string; tool?: string; elapsed_s?: number; seconds?: number; forced?: boolean; [key: string]: unknown }
type Process = { nodes?: Step[]; steps?: Step[]; searched?: unknown[]; research_count?: number; removed?: { text: string; reason: string }[] }
type Tokens = { input: number; cached_input: number; output: number }
type Turn = { id: number; conversation_id: number; question: string; status: string; outcome: string | null; answer_md: string | null; citations: Citation[]; removed_count: number; not_found: string[]; notices: string[]; process: Process; stage?: string; elapsed_s?: number; started_at: string; finished_at: string | null; research_count: number; error: string | null; tokens?: Tokens }
type Conversation = { id: number; title: string; turns: Turn[] }
type Title = { id: number; title: string; running: boolean }
type Selection = { turnId: number; number: number; mail: Mail | null; excerpt?: Excerpt }
const STAGES: Record<string, string> = { prepare: '질문 준비 중', agent: '질문 검토 중', tools: '근거 찾는 중', fallback: '찾은 근거 정리 중', verify: '근거 확인 중', finalize: '답변 정리 중', qa_main: '메인 에이전트', qa_evidence: '근거 찾기', qa_reader: '읽기·탐색', qa_verify: '근거 확인', qa_inquiry: '문의 판정', qa_compact: '대화 요약', qa_coverage: '답 점검' }
const TOOLS: Record<string, string> = { find_evidence: '근거 찾기', explore: '읽기·탐색', search_evidence: '근거 검색', read_mail: '메일 읽기', read_file: '첨부 읽기', count_mails: '메일 개수 조회', list_mails: '메일 목록 조회', list_unreplied: '미회신 목록 조회', find_attachment: '첨부 파일로 메일 찾기', ask_image: '이미지에 묻기', get_thread: '스레드 읽기', thread_status: '스레드 상태 보기', grep_mail: '글자 찾기', plan: '하위 질문 목록', calculate: '계산', read_thread: '스레드 읽기', read_wiki: '위키 읽기', research: '다시 검색', submit_answer: '답변 작성', check_coverage: '답 점검' }
const NOTICES: Record<string, string> = { keyword_only: '의미 검색이 준비되지 않아 키워드 검색만 사용했습니다.', no_identity: '내 주소가 없어 나에게 온 메일과 미회신 여부를 확인할 수 없습니다.', limit_reached: '실행 한도에 도달해 지금까지 찾은 근거로 답했습니다.', inquiry_partial: '일부 메일의 문의 여부를 확인하지 못했습니다.' }
const ERRORS: Record<string, string> = { interrupted: '서버가 다시 시작되어 실행이 끊겼습니다.', tools_unsupported: '이 모델은 표준 도구 호출을 지원하지 않습니다. 설정에서 도구 호출 방식을 JSON으로 바꾸세요.', verify_failed: '근거 확인에 실패했습니다. 확인하지 않은 답변은 표시하지 않습니다.', internal: '질문 실행에 실패했습니다.', llm_unavailable: '모델 연결을 사용할 수 없습니다.', timeout: '실행 시간이 초과되었습니다.', rate_limited: '모델 요청 한도에 도달했습니다. 잠시 뒤 다시 시도하세요.', source_gone: '실행 중 출처 메일에 접근할 수 없게 되었습니다.' }
const REASONS: Record<string, string> = { unsupported: '근거가 뒷받침하지 않음', unsourced: '출처가 없음' }
const routeId = () => Number(/^#ask\/(\d+)$/.exec(window.location.hash)?.[1]) || null
const seconds = (turn: Turn) => Math.floor(turn.elapsed_s ?? Math.max(0, (Date.parse(turn.finished_at ?? new Date().toISOString()) - Date.parse(turn.started_at)) / 1000))
const mails = (citation: Citation) => citation.mail ? [citation.mail] : citation.query?.mails ?? []
const count = (value: number) => value.toLocaleString('ko-KR')
// 턴이 지금까지 쓴 모델 토큰 누적. 캐시에서 읽은 입력은 있을 때만 보인다.
const tokenText = (tokens: Tokens) => `토큰 입력 ${count(tokens.input)}${tokens.cached_input > 0 ? ` (캐시 ${count(tokens.cached_input)})` : ''} · 출력 ${count(tokens.output)}`
// 끝난 턴은 조용한 한 줄로 남긴다. 모두 0이면(토큰 기록 이전 턴, 모델을 부르기 전에 끝난 턴) 보이지 않는다.
const TokenLine = ({ tokens }: { tokens?: Tokens }) => tokens && tokens.input + tokens.output > 0 ? <p className="qa-tokens">{tokenText(tokens)}</p> : null

function initialSelection(turn?: Turn): Selection | null {
  if (!turn) return null
  const citation = turn.citations.find(c => mails(c).some(m => !m.gone)) ?? turn.citations[0]
  return citation ? { turnId: turn.id, number: citation.number, mail: mails(citation).find(m => !m.gone) ?? null, excerpt: citation.excerpts[0] } : { turnId: turn.id, number: 0, mail: null }
}

function mailboxHref(filters: NonNullable<NonNullable<Citation['query']>['mailbox_filter']>) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(filters)) for (const item of Array.isArray(value) ? value : [value]) params.append(key, String(item))
  return `/?${params.toString()}#mail`
}

function ProcessView({ turn }: { turn: Turn }) {
  const [trace, setTrace] = useState<string[] | null>(null)
  const [traceError, setTraceError] = useState('')
  const nodes = turn.process.nodes ?? []
  const loadTrace = async () => {
    try { setTrace((await request<{ lines: string[] }>(`/qa/turns/${turn.id}/trace`)).lines); setTraceError('') }
    catch (e) { setTraceError(e instanceof HttpError && e.status === 404 ? '이 턴에는 상세 기록이 없습니다.' : '상세 기록을 읽지 못했습니다.') }
  }
  return <details className="qa-process"><summary>과정 보기 · {nodes.length}단계 · {seconds(turn)}초</summary>
    <ol>{nodes.map((step, i) => <li key={i}>{STAGES[step.stage ?? ''] ?? '실행 단계'} · {Math.floor(step.elapsed_s ?? 0)}초</li>)}</ol>
    {(turn.process.steps ?? []).map((step, i) => <div key={i}>
      <p>{TOOLS[step.tool ?? ''] ?? '도구 실행'}{step.tool === 'find_evidence' && step.forced && ' · 자동'} · {Math.round((step.seconds ?? 0) * 10) / 10}초{typeof step.evidence_count === 'number' && ` · 읽은 근거 ${step.evidence_count}개`}</p>
      {step.conditions != null && <pre>{JSON.stringify(step.conditions, null, 2)}</pre>}
    </div>)}
    <p>다시 검색 {turn.process.research_count ?? turn.research_count}회</p>
    {!!turn.process.searched?.length && <div>찾아본 조건<pre>{JSON.stringify(turn.process.searched, null, 2)}</pre></div>}
    {!!turn.process.removed?.length && <details><summary>뺀 내용과 이유</summary>{turn.process.removed.map((item, i) => <p key={i}>{item.text} · {REASONS[item.reason] ?? '근거를 확인하지 못함'}</p>)}</details>}
    <div className="qa-trace">{trace === null ? <button type="button" onClick={() => void loadTrace()}>상세 기록 불러오기</button> : trace.map((line, i) => <details key={i}><summary>상세 기록 {i + 1}</summary><pre>{line}</pre></details>)}{traceError && <p role="status">{traceError}</p>}</div>
  </details>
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
  const [sidebar, setSidebar] = useState(false)
  const [deleting, setDeleting] = useState<number | null>(null)
  const [mobile, setMobile] = useState<'conversation' | 'sources'>('conversation')
  const [mobileViewer, setMobileViewer] = useState(false)
  const [image, setImage] = useState<{ url: string; alt: string } | null>(null)
  const drawer = useRef<HTMLDialogElement>(null)
  const imageDialog = useRef<HTMLDialogElement>(null)
  const opener = useRef<HTMLButtonElement>(null)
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
        setMobile('conversation'); setMobileViewer(false)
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
    let timer: number | undefined
    const poll = async () => {
      try {
        const turn = await request<Turn>(`/qa/turns/${tid}`, undefined, abort.signal)
        if (abort.signal.aborted) return
        setError(current => current.startsWith('진행 상태를 읽지 못했습니다.') ? '' : current)
        setConversation(current => current?.id === turn.conversation_id ? { ...current, turns: current.turns.map(t => t.id === turn.id ? turn : t) } : current)
        if (turn.status !== 'running') {
          setRunningId(null)
          if (turn.status === 'done' && turn.conversation_id === id) setSelection(initialSelection(turn))
          void refreshTitles().catch(() => {})
          return
        }
        setRunningId(turn.id)
      } catch (e) {
        if (abort.signal.aborted) return
        setError(e instanceof HttpError && e.status === 404 ? '실행 중인 대화가 삭제되었습니다.' : '진행 상태를 읽지 못했습니다. 연결을 확인하세요. 자동으로 다시 확인합니다.')
        if (e instanceof HttpError && e.status === 404) {
          setRunningId(null)
          if (running?.id === tid) {
            setConversation(null); setSelection(null)
            window.location.hash = '#ask'
          }
          void refreshTitles().catch(() => {})
          return
        }
      }
      timer = window.setTimeout(() => void poll(), 1000)
    }
    void poll()
    return () => { abort.abort(); window.clearTimeout(timer) }
  }, [runningId, running?.id, id])

  useEffect(() => {
    if (sidebar && !drawer.current?.open) drawer.current?.showModal()
    if (!sidebar && drawer.current?.open) drawer.current.close()
  }, [sidebar])
  useEffect(() => {
    if (image && !imageDialog.current?.open) imageDialog.current?.showModal()
    if (!image && imageDialog.current?.open) imageDialog.current.close()
  }, [image])

  const closeSidebar = () => { setSidebar(false); setDeleting(null); opener.current?.focus() }
  const select = (turn: Turn, citation: Citation, mail?: Mail, reveal = true, seq?: number) => {
    setSelection({ turnId: turn.id, number: citation.number, mail: mail ?? mails(citation).find(m => !m.gone) ?? null, excerpt: citation.excerpts.find(e => e.seq === seq) ?? citation.excerpts[0] })
    if (reveal) { setMobile('sources'); setMobileViewer(!!(mail ?? mails(citation).find(m => !m.gone)) && !(mail?.gone)) }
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
        setConversation(current => current && ({ ...current, turns: current.turns.map(t => t.id === turn.id ? { ...t, status: 'running', stage: 'prepare', answer_md: null, citations: [], tokens: undefined } : t) }))
        setRunningId(ids.turn_id)
      }
      void refreshTitles().catch(() => {})
    } catch (e) { setError(e instanceof Error ? e.message : '요청을 처리하지 못했습니다.') }
    finally { submitting.current = false }
  }
  const remove = async (cid: number) => {
    try {
      await request(`/qa/conversations/${cid}`, undefined, undefined, 'DELETE')
      setDeleting(null)
      if (cid === id) { setConversation(null); setSelection(null); setRunningId(null); navigate(null) }
      await refreshTitles()
    } catch (e) { setError(e instanceof Error ? e.message : '대화를 삭제하지 못했습니다.') }
  }
  const openImage = (turn: Turn, url: string, alt: string, mid: number) => {
    const citation = turn.citations.find(c => mails(c).some(m => m.mail_id === mid && !m.gone))
    if (!citation) return
    select(turn, citation, mails(citation).find(m => m.mail_id === mid))
    setImage({ url, alt })
  }
  const excerpt = selection?.excerpt
  const selectedMail = selection?.mail && !selection.mail.gone ? selection.mail : null
  const viewerHref = selectedMail ? `/mail/${selectedMail.mail_id}${excerpt?.attachment_id ? `/attachment/${excerpt.attachment_id}` : ''}#${new URLSearchParams({ ...(noFind(excerpt) ? {} : { find: excerpt?.text ?? '', ...(excerpt?.fallback ? { fallback: excerpt.fallback } : {}) }), ...(excerpt?.blob_hash ? { file: excerpt.blob_hash } : {}) })}` : ''

  return <section className={`qa-screen qa-mobile-${mobile}${mobileViewer ? ' qa-mobile-viewer' : ''}`} aria-label="질문 대화">
    <div className="qa-toolbar"><button type="button" ref={opener} onClick={() => setSidebar(true)}>☰ 이전 대화</button>{traceEnabled && <span className="hint">상세 기록 켜짐</span>}<ThemeToggle /></div>
    <div className="qa-mobile-tabs"><button type="button" className={mobile === 'conversation' ? 'tab active' : 'tab'} onClick={() => setMobile('conversation')}>대화</button><button type="button" className={mobile === 'sources' ? 'tab active' : 'tab'} onClick={() => { setMobile('sources'); setMobileViewer(false) }}>출처 {selectedTurn?.citations.length ?? 0}</button></div>
    {error && <p className="error" role="alert">{error}</p>}
    <div className="qa-layout">
      <section className="qa-conversation" aria-label="현재 대화"><h3>{conversation?.title ?? '새 대화'}</h3>
        <div className="qa-history">{loading ? <p>대화를 읽고 있습니다.</p> : !conversation?.turns.length ? <p className="muted">메일에 대해 질문해 보세요.</p> : conversation.turns.map((turn, i) => <article className="qa-turn card" key={turn.id}>
          <h4>{turn.question}</h4>
          {turn.status === 'running' ? <div className="qa-progress" role="status"><p>{STAGES[turn.stage ?? 'prepare'] ?? '실행 중'} · {seconds(turn)}초{turn.tokens && ` · ${tokenText(turn.tokens)}`}</p><button type="button" onClick={() => void control(turn, 'stop')}>중지</button></div> : turn.status === 'done' ? <>
            <AnswerMarkdown text={turn.answer_md ?? ''} imageMailIds={turn.citations.flatMap(c => mails(c).filter(m => !m.gone).map(m => m.mail_id))} selected={selection?.turnId === turn.id ? selection.number : undefined} onCitation={(number, seq) => { const citation = turn.citations.find(c => c.number === number); if (citation) select(turn, citation, undefined, true, seq) }} onImage={(url, alt, mid) => openImage(turn, url, alt, mid)} />
            <div className="qa-notices">{turn.outcome === 'unknown' && <p>메일에서 근거를 찾지 못했습니다</p>}{turn.removed_count > 0 && <p>근거를 확인하지 못해 뺀 내용 {turn.removed_count}건</p>}{turn.not_found.map((text, n) => <p key={n}>확인하지 못한 것: {text}</p>)}{turn.notices.map((notice, n) => <p key={n}>{NOTICES[notice] ?? '일부 내용을 확인하지 못했습니다.'}</p>)}{turn.outcome === 'unknown' && !!turn.process.searched?.length && <div>찾아본 조건<pre>{JSON.stringify(turn.process.searched, null, 2)}</pre></div>}</div>
            <button type="button" className="qa-turn-sources" onClick={() => { setSelection(initialSelection(turn)); setMobile('sources'); setMobileViewer(false) }}>이 답변의 출처 {turn.citations.length}개</button>
            <ProcessView turn={turn} />
            <TokenLine tokens={turn.tokens} />
          </> : <div role="status"><p>{turn.status === 'stopped' ? '중지됨' : ERRORS[turn.error ?? 'internal'] ?? '질문 실행에 실패했습니다.'}</p><TokenLine tokens={turn.tokens} />{i === (conversation?.turns.length ?? 0) - 1 && <button type="button" disabled={busy} onClick={() => void control(turn, 'retry')}>다시 시도</button>}</div>}
        </article>)}</div>
        <form className="qa-input" onSubmit={e => { e.preventDefault(); void submit() }}><label htmlFor="qa-question">질문 입력</label><textarea id="qa-question" value={draft} maxLength={2000} onChange={e => setDraft(e.target.value)} placeholder="메일에 대해 물어보세요" /><div className="qa-send"><small>{busy ? '실행 중에는 다음 질문을 보낼 수 없습니다.' : '질문은 2,000자까지 입력할 수 있습니다.'}</small><button type="submit" disabled={busy || loading || !draft.trim()}>보내기</button></div></form>
      </section>
      <section className="qa-sources" aria-label="출처 영역">
        <section className="qa-source-list"><h3>출처 {selectedTurn?.citations.length ?? 0}</h3><div className="qa-source-scroll" ref={sourceList}>{!selectedTurn?.citations.length ? <p className="muted">출처 없음</p> : selectedTurn.citations.map(citation => <div className="qa-citation-group" key={citation.number} data-citation={citation.number}>
          {citation.query?.tool === 'calculate' ? <div className="qa-query"><strong>출처 {citation.number} · 계산</strong><p>계산: {citation.query.expression} = {citation.query.result}{citation.query.sources?.length ? ` (근거 ${citation.query.sources.map(n => `[${n}]`).join('')})` : ''}</p></div> : citation.query && <div className="qa-query"><strong>출처 {citation.number} · {citation.query.label ?? '조회 조건'}</strong><p>{citation.query.count ?? citation.query.mails.length}통</p>{citation.query.conditions && <pre>{JSON.stringify(citation.query.conditions, null, 2)}</pre>}{citation.query.mailbox_filter != null && <a href={mailboxHref(citation.query.mailbox_filter)}>메일함에서 모두 보기</a>}</div>}
          {mails(citation).map(mail => mail.gone ? <p className="qa-gone" key={mail.mail_id}>출처 {citation.number}: 더 이상 접근할 수 없는 출처</p> : <button type="button" key={mail.mail_id} className={`qa-mail-row${selection?.number === citation.number && selectedMail?.mail_id === mail.mail_id ? ' selected' : ''}`} aria-label={`출처 ${citation.number}: ${mail.subject || '(제목 없음)'}`} aria-pressed={selection?.number === citation.number && selectedMail?.mail_id === mail.mail_id} onClick={() => select(selectedTurn, citation, mail)}>
            <MailListContent sender={mail.sender_name || mail.sender_address || '(보낸 사람 없음)'} senderTitle={[mail.sender_name, mail.sender_address].filter(Boolean).join(' · ')} subject={mail.subject ?? null} date={mail.date ?? null} preview={`[${citation.number}] ${mail.summary || citation.excerpts[0]?.fallback || ''}`} fallback={!mail.summary} hasAttachments={mail.has_attachment} />
          </button>)}
          {citation.mail && !citation.mail.gone && citation.excerpts.filter(imageAnswer).map(e => <figure className="qa-image-answer" key={e.seq}><img src={`/api/mails/${citation.mail?.mail_id}/images/${e.blob_hash}`} alt="" /><figcaption>이미지 확인: {e.text}</figcaption></figure>)}
        </div>)}</div></section>
        <section className="qa-viewer" aria-label="출처 메일"><div className="qa-viewer-toolbar"><button type="button" className="qa-back" onClick={() => setMobileViewer(false)}>← 출처 목록</button>{selectedMail && <a href={viewerHref} target="_blank" rel="noreferrer">새 창에서 열기</a>}</div><div className="qa-viewer-scroll">{selectedMail ? <ViewerContent key={selectedMail.mail_id} mailId={selectedMail.mail_id} embedded highlight={excerpt ? (noFind(excerpt) ? { text: '', fallback: '', attachmentId: excerpt.attachment_id, blobHash: excerpt.blob_hash } : { text: excerpt.text, fallback: excerpt.fallback, attachmentId: excerpt.attachment_id, blobHash: excerpt.blob_hash }) : undefined} onSelect={mid => setSelection(current => current && ({ ...current, mail: { mail_id: mid, gone: false }, excerpt: undefined }))} /> : <p className="muted">목록에서 메일을 선택하면 여기에서 읽을 수 있습니다.</p>}</div></section>
      </section>
    </div>
    <dialog className="qa-drawer" ref={drawer} aria-label="이전 대화" onCancel={e => { e.preventDefault(); closeSidebar() }} onClose={() => { setSidebar(false); opener.current?.focus() }} onClick={e => { if (e.target === e.currentTarget) { const rect = e.currentTarget.getBoundingClientRect(); if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) closeSidebar() } }}>
      <div className="qa-drawer-title"><h3>이전 대화</h3><button type="button" onClick={closeSidebar} autoFocus>닫기</button></div><button type="button" onClick={() => { navigate(null); setConversation(null); setSelection(null); setDraft(''); closeSidebar() }}>새 대화</button>
      {!titles.length && <p>이전 대화가 없습니다.</p>}{titles.map(title => <div className="qa-title" key={title.id}><button type="button" className="qa-title-select" onClick={() => { navigate(title.id); closeSidebar() }}>{title.title}{title.running && <small> · 실행 중</small>}</button>{deleting === title.id ? <div><p>이 대화를 삭제할까요?</p><button type="button" onClick={() => void remove(title.id)}>삭제 확인</button><button type="button" onClick={() => setDeleting(null)}>취소</button></div> : <button type="button" aria-label="삭제" onClick={() => setDeleting(title.id)}>삭제</button>}</div>)}
    </dialog>
    <dialog className="qa-image-dialog" ref={imageDialog} aria-label="내용 이미지 확대" onCancel={e => { e.preventDefault(); setImage(null) }} onClose={() => setImage(null)}>{image && <><button type="button" onClick={() => setImage(null)}>닫기</button><img src={image.url} alt={image.alt} /></>}</dialog>
  </section>
}
