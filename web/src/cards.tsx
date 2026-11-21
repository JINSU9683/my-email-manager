import { useCallback, useEffect, useRef, useState, type MouseEvent } from 'react'
import { FilterChip } from './filter-chip.tsx'
import { request } from './http.ts'
import { MailDate, MailListContent } from './mail-list.tsx'

const STATES = { open: '미결', resolved: '종결', unknown: '모름' } as const
const ROLES: Record<string, string> = { request: '요청', answer: '답', decision: '결정', report: '보고', ack: '확인', notice: '알림' }
const KINDS = { decision: '결정', change: '변경', result: '결과', action: '요청' } as const
const COMPLETION: Record<string, string> = { open: '미완료', done: '완료', unknown: '모름' }
type State = keyof typeof STATES
type Kind = keyof typeof KINDS
type Person = { name: string | null; address: string | null }
type CardLine = {
  thread_id: number; subject: string; last_at: string; mail_count: number
  status: 'done' | 'failed'; state: State; summary: string; counts: Record<Kind, number>
}
type CardMail = {
  mail_id: number; sent_at: string | null; sender: string; role: string | null; line: string; after_card: boolean
}
type Item = { kind: Kind; text: string; owner: string; due: string; item_state: string; mail_id: number; quote: string }
type CardDetail = CardLine & {
  detail: string; participants: Person[]; first_at: string; method: 'llm' | 'rule'; model: string | null
  created_at: string; truncated: boolean; new_mails: number; state_mail_id: number | null
  state_quote: string; mails: CardMail[]; items: Item[]
}
type Page = { items: CardLine[]; next_cursor: string | null; has_cards: boolean }
type ListResult = { query: string; page?: Page; error?: string }

const selectedThread = () => Number(/^#cards\/(\d+)$/.exec(window.location.hash)?.[1]) || null
const readFilters = () => new URLSearchParams(
  [...new URLSearchParams(window.location.search)].filter(([key]) => ['q', 'state', 'failed'].includes(key)),
)

function writeURL(params: URLSearchParams, selected: number | null) {
  const search = params.toString()
  window.history.replaceState(null, '', `${window.location.pathname}${search ? `?${search}` : ''}#cards${selected ? `/${selected}` : ''}`)
}

function CardFilterChip({ active, label, toggle }: { active: boolean; label: string; toggle: () => void }) {
  return active
    ? <FilterChip label={label} onEdit={toggle} onRemove={toggle}>{label}</FilterChip>
    : <button type="button" aria-pressed={false} onClick={toggle}>{label}</button>
}

function StateBadge({ state }: { state: State }) {
  return <span className={`cards-state cards-state-${state}`}>{STATES[state]}</span>
}

function EvidenceLink({ mid, quote }: { mid: number; quote: string }) {
  return <a className="cards-evidence" href={`/mail/${mid}#${new URLSearchParams({ find: quote })}`} target="_blank" rel="noopener noreferrer">{quote}</a>
}

function CardReading({ selected, onBack, onOpenMail }: { selected: number; onBack: () => void; onOpenMail: (mid: number) => void }) {
  const [card, setCard] = useState<CardDetail | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    void request<CardDetail>(`/cards/${selected}`, undefined, controller.signal)
      .then(value => { if (!controller.signal.aborted) setCard(value) })
      .catch(e => { if (!controller.signal.aborted) setError(String(e)) })
    return () => controller.abort()
  }, [selected])

  const openMail = (event: MouseEvent<HTMLAnchorElement>, mid: number) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    onOpenMail(mid)
  }
  return <>
    <div className="reading-actions"><button type="button" className="mailbox-back" onClick={onBack}>목록으로</button></div>
    {error && <p role="alert" className="error">{error}</p>}
    {!card && !error && <p role="status" className="muted">스레드 카드를 읽고 있습니다.</p>}
    {card && <article className="card cards-detail">
      <p className="cards-ai-notice">AI가 만든 카드입니다. 원문과 다를 수 있습니다</p>
      <header>
        <h3>{card.subject}</h3>
        {card.participants.length > 0 && <p>{card.participants.map(person => person.name || person.address).join(' · ')}</p>}
        <p className="muted"><MailDate date={card.first_at} /> ~ <MailDate date={card.last_at} /> · 메일 {card.mail_count}통</p>
        <p className="muted">{card.method === 'llm' ? 'AI' : '규칙'}{card.model && ` · ${card.model}`} · <time dateTime={card.created_at}>{new Date(card.created_at).toLocaleString('ko-KR')}</time>에 만듦</p>
        {card.status === 'failed' && <p><span className="cards-state cards-failed">카드 실패</span></p>}
        {card.new_mails > 0 && <p className="hint">카드 이후 새 메일 {card.new_mails}통</p>}
        {card.truncated && <p className="hint">일부 메일만 보고 만든 카드</p>}
      </header>
      {card.summary && <section><h4>요약</h4><p>{card.summary}</p></section>}
      {card.detail && <section>
        <h4>상세</h4>
        <p className="cards-judgment">AI 판단</p>
        <p>{card.detail}</p>
      </section>}
      <section>
        <h4>진행 상태</h4>
        <p><StateBadge state={card.state} /> <span className="cards-judgment">AI 판단</span></p>
        {card.state_mail_id !== null && card.state_quote && <EvidenceLink mid={card.state_mail_id} quote={card.state_quote} />}
      </section>
      <section>
        <h4>메일</h4>
        <ul className="cards-mails">{card.mails.map(mail => <li key={mail.mail_id}>
          <a href={`/#mail/${mail.mail_id}`} onClick={event => openMail(event, mail.mail_id)} className="cards-mail-link">
            <span className="cards-mail-heading">
              <MailDate date={mail.sent_at} />
              <strong>{mail.sender}</strong>
              {mail.role && ROLES[mail.role] && <span>{ROLES[mail.role]}</span>}
              {mail.after_card && <span className="cards-judgment">카드 이후</span>}
            </span>
            {mail.line && <span>{mail.line}</span>}
          </a>
        </li>)}</ul>
      </section>
      {(Object.keys(KINDS) as Kind[]).map(kind => {
        const items = card.items.filter(item => item.kind === kind)
        return items.length > 0 && <section key={kind}>
          <h4>{KINDS[kind]}</h4>
          <ul className="cards-items">{items.map((item, index) => <li key={index}>
            <p>{item.text}</p>
            <div className="cards-item-meta">
              {item.owner && <span>담당 {item.owner}</span>}
              {item.due && <span>기한 {item.due}</span>}
              {kind === 'action' && <span>{COMPLETION[item.item_state] ?? '모름'} <span className="cards-judgment">AI 판단</span></span>}
            </div>
            {item.quote && <EvidenceLink mid={item.mail_id} quote={item.quote} />}
          </li>)}</ul>
        </section>
      })}
    </article>}
  </>
}

export function CardsView({ onOpenMail }: { onOpenMail: (mid: number) => void }) {
  const [params, setParams] = useState(readFilters)
  const [selected, setSelected] = useState(selectedThread)
  const [result, setResult] = useState<ListResult | null>(null)
  const [moreError, setMoreError] = useState('')
  const [retry, setRetry] = useState(0)
  const list = useRef<HTMLDivElement>(null)
  const sentinel = useRef<HTMLDivElement>(null)
  const nextRequest = useRef<AbortController | null>(null)
  const query = params.toString()
  const current = result?.query === query ? result : null
  const page = current?.page
  const items = page?.items ?? []
  const states = params.getAll('state')
  const failed = params.get('failed') === '1'

  useEffect(() => {
    const sync = () => { setParams(readFilters()); setSelected(selectedThread()) }
    window.addEventListener('hashchange', sync)
    window.addEventListener('popstate', sync)
    return () => {
      window.removeEventListener('hashchange', sync)
      window.removeEventListener('popstate', sync)
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      setMoreError('')
      void request<Page>(`/cards?${query}`, undefined, controller.signal).then(value => {
        if (controller.signal.aborted) return
        list.current?.scrollTo(0, 0)
        setResult({ query, page: value })
      }).catch(e => {
        if (!controller.signal.aborted) setResult({ query, error: String(e) })
      })
    }, 180)
    return () => {
      window.clearTimeout(timer)
      controller.abort()
      nextRequest.current?.abort()
      nextRequest.current = null
    }
  }, [query, retry])

  const loadNext = useCallback(async () => {
    if (!page?.next_cursor || nextRequest.current) return
    const controller = new AbortController()
    nextRequest.current = controller
    const next = new URLSearchParams(query)
    next.set('cursor', page.next_cursor)
    try {
      const value = await request<Page>(`/cards?${next}`, undefined, controller.signal)
      if (!controller.signal.aborted) {
        setResult(old => old === current ? { query, page: { ...value, items: [...page.items, ...value.items] } } : old)
        setMoreError('')
      }
    } catch (e) {
      if (!controller.signal.aborted) setMoreError(String(e))
    } finally {
      if (nextRequest.current === controller) nextRequest.current = null
    }
  }, [current, page, query])

  useEffect(() => {
    if (!page?.next_cursor || moreError || !sentinel.current || !list.current) return
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) void loadNext()
    }, { root: list.current, rootMargin: '96px' })
    observer.observe(sentinel.current)
    return () => observer.disconnect()
  }, [loadNext, moreError, page?.next_cursor])

  const select = (id: number | null) => { setSelected(id); writeURL(params, id) }
  const apply = (next: URLSearchParams) => {
    nextRequest.current?.abort()
    nextRequest.current = null
    setMoreError('')
    setParams(next)
    writeURL(next, selected)
  }
  const toggleState = (state: State) => {
    const next = new URLSearchParams(params)
    if (states.includes(state)) next.delete('state', state)
    else next.append('state', state)
    apply(next)
  }

  return <section className={`mailbox-layout${selected ? ' reading' : ''}`}>
    <section className="mailbox-left" aria-label="스레드 카드 거르기와 목록">
      <div className="mailbox-toolbar">
        <label>빠른 거르기 <input aria-label="빠른 거르기" value={params.get('q') ?? ''} maxLength={200} onChange={event => {
          const next = new URLSearchParams(params)
          if (event.target.value) next.set('q', event.target.value)
          else next.delete('q')
          apply(next)
        }} /></label>
        <div className="actions mailbox-quick" role="group" aria-label="카드 상태 거르기">
          {(Object.keys(STATES) as State[]).map(state => <CardFilterChip key={state} active={states.includes(state)} label={STATES[state]} toggle={() => toggleState(state)} />)}
          <CardFilterChip active={failed} label="카드 실패만" toggle={() => {
            const next = new URLSearchParams(params)
            if (failed) next.delete('failed')
            else next.set('failed', '1')
            apply(next)
          }} />
        </div>
      </div>
      {!current && <p role="status" className="muted">카드 목록을 읽고 있습니다.</p>}
      {current?.error && <p role="alert" className="error">{current.error} <button type="button" onClick={() => setRetry(i => i + 1)}>다시 시도</button></p>}
      {page && items.length === 0 && (page.has_cards
        ? <p className="muted"><span>조건에 맞는 카드 없음</span> · <button type="button" onClick={() => apply(new URLSearchParams())}>거르기 지우기</button></p>
        : <p className="muted">아직 만든 스레드 카드가 없습니다(메일 해석 시간대에 만들어집니다)</p>)}
      <div className="mailbox-list" ref={list} role="listbox" aria-label="스레드 카드 목록" tabIndex={0}
        aria-activedescendant={items.some(row => row.thread_id === selected) ? `card-row-${selected}` : undefined}
        onKeyDown={event => {
          if (items.length === 0 || !['ArrowDown', 'ArrowUp'].includes(event.key)) return
          event.preventDefault()
          const index = items.findIndex(row => row.thread_id === selected)
          const down = event.key === 'ArrowDown'
          const next = index === -1 ? (down ? 0 : items.length - 1) : Math.max(0, Math.min(items.length - 1, index + (down ? 1 : -1)))
          const id = items[next].thread_id
          select(id)
          list.current?.querySelector(`#card-row-${id}`)?.scrollIntoView({ block: 'nearest' })
        }}>
        {items.map(row => <div role="option" aria-selected={row.thread_id === selected} className="mailbox-row" key={row.thread_id} id={`card-row-${row.thread_id}`} onClick={() => {
          list.current?.focus({ preventScroll: true })
          select(row.thread_id)
        }}>
          <MailListContent className="cards-list-content" subject={row.subject} date={row.last_at} preview={row.summary} details={<>
            <span>메일 {row.mail_count}통</span>
            <StateBadge state={row.state} />
            <span>항목 {Object.values(row.counts).reduce((total, count) => total + count, 0)}개</span>
            {row.status === 'failed' && <span className="cards-state cards-failed">카드 실패</span>}
          </>} />
        </div>)}
        <div ref={sentinel} className="mailbox-sentinel" />
      </div>
      {moreError && <p role="alert" className="error">{moreError}</p>}
      {page?.next_cursor && <button type="button" onClick={() => void loadNext()}>50줄 더 보기</button>}
    </section>
    <section className="mailbox-reading" aria-label="스레드 카드 상세">
      {selected ? <CardReading key={selected} selected={selected} onOpenMail={onOpenMail} onBack={() => {
        select(null)
        window.requestAnimationFrame(() => list.current?.focus({ preventScroll: true }))
      }} /> : <p className="muted mailbox-placeholder">목록에서 스레드 카드를 선택하세요.</p>}
    </section>
  </section>
}
