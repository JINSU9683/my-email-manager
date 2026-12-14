import { useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type MouseEvent } from 'react'
import { History, Inbox, ListFilter, Mail, Search, SearchX, Star, StickyNote, X } from 'lucide-react'
import { QaRoot } from './components/qa-root.tsx'
import { Button } from './components/ui/button.tsx'
import { Input } from './components/ui/input.tsx'
import { Sheet, SheetContent, SheetTitle } from './components/ui/sheet.tsx'
import { SidebarProvider, SidebarTrigger } from './components/ui/sidebar.tsx'
import { CardsGraph } from './cards-graph.tsx'
import { CardsSidebar } from './cards-sidebar.tsx'
import { IssueList, type CardIssue } from './card-issues.tsx'
import { FilterChip } from './filter-chip.tsx'
import { useIsMobile } from './hooks/use-mobile.ts'
import { request } from './http.ts'
import { MailDate, MailListContent } from './mail-list.tsx'
import { bucketTimes } from './lib/time-buckets.ts'
import { TimeStrip } from './time-strip.tsx'
import './cards.css'

const STATES = { open: '미결', resolved: '종결', unknown: '모름' } as const
const ROLES: Record<string, string> = { request: '요청', answer: '답', decision: '결정', report: '보고', ack: '확인', notice: '알림' }
const KINDS = { decision: '결정', change: '변경', result: '결과', action: '요청' } as const
const COMPLETION: Record<string, string> = { open: '미완료', done: '완료', unknown: '모름' }
const PRIORITY_WEIGHTS = { large: 2.2, medium: 1.55, small: 1 }
const PRIORITY_BAND_SIZE = 3
type State = keyof typeof STATES
type Kind = keyof typeof KINDS
type Person = { name: string | null; address: string | null }
type CardLine = {
  thread_id: number; subject: string; last_at: string; mail_count: number
  status: 'done' | 'failed'; state: State; summary: string; counts: Record<Kind, number>; favorite: boolean
}
type CardMail = {
  mail_id: number; sent_at: string | null; sender: string; role: string | null; line: string; after_card: boolean
}
type Item = { kind: Kind; text: string; owner: string; due: string; item_state: string; mail_id: number; quote: string }
type CardDetail = CardLine & {
  detail: string; participants: Person[]; first_at: string; method: 'llm' | 'rule'; model: string | null
  created_at: string; truncated: boolean; new_mails: number; state_mail_id: number | null
  state_quote: string; mails: CardMail[]; items: Item[]
  format: number; issues: CardIssue[]; reflected: number; total: number
}
type Page = { items: CardLine[]; next_cursor: string | null; has_cards: boolean }
type ListResult = { query: string; page?: Page; error?: string }
type FavoriteRefresh = { query: string; count: number; focusId: string | null }
type CardGroup = { key: string; label: string; rows: CardLine[] }

const selectedThread = () => Number(/^#cards\/(\d+)$/.exec(window.location.hash)?.[1]) || null
const readFilters = () => new URLSearchParams(
  [...new URLSearchParams(window.location.search)].filter(([key]) => ['q', 'state', 'failed', 'sort', 'view'].includes(key)),
)

function cardQuery(params: URLSearchParams) {
  const query = new URLSearchParams(params)
  if (isTimelineView(query.get('view'))) query.set('sort', 'timeline')
  else if (query.get('sort') === 'timeline') query.delete('sort')
  query.delete('view')
  return query.toString()
}

function isTimelineView(view: string | null) {
  return view === 'priority' || view === 'feed'
}

function fetchCardPage(query: string, signal: AbortSignal, cursor?: string) {
  const params = new URLSearchParams(query)
  if (cursor) params.set('cursor', cursor)
  return request<Page>(`/cards?${params}`, undefined, signal)
}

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

function localMidnight(date: Date, offset = 0) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate() + offset).getTime()
}

function groupBoardCards(rows: CardLine[], sort: 'recent' | 'open', today: number) {
  const date = new Date(today)
  const tomorrow = localMidnight(date, 1)
  const yesterday = localMidnight(date, -1)
  const weekStart = localMidnight(date, -6)
  return groupCards(rows, row => {
    if (sort === 'open') return row.state === 'open' ? '미결 스레드' : '그 외 스레드'
    const stamp = row.last_at ? new Date(row.last_at).getTime() : NaN
    if (!Number.isFinite(stamp)) return '날짜 없음'
    if (stamp >= tomorrow) return '오늘 이후'
    if (stamp >= today) return '오늘'
    if (stamp >= yesterday) return '어제'
    return stamp >= weekStart ? '지난 7일' : '그 이전'
  })
}

function groupFeedCards(rows: CardLine[], today: number) {
  const yesterday = localMidnight(new Date(today), -1)
  return groupCards(rows, row => String(localMidnight(new Date(row.last_at || NaN))), key => {
    const day = Number(key)
    if (!Number.isFinite(day)) return '날짜 없음'
    if (day === today) return '오늘'
    if (day === yesterday) return '어제'
    return new Date(day).toLocaleDateString('ko-KR', { dateStyle: 'long' })
  })
}

function groupCards(rows: CardLine[], keyFor: (row: CardLine) => string, labelFor = (key: string) => key) {
  const groups: CardGroup[] = []
  const keyOccurrences = new Map<string, number>()
  let previousKey: string | undefined
  for (const row of rows) {
    const key = keyFor(row)
    const previous = groups.at(-1)
    // Join adjacent cards without changing the order across fetched pages.
    if (previous && previousKey === key) {
      previous.rows.push(row)
    } else {
      const occurrence = (keyOccurrences.get(key) ?? 0) + 1
      keyOccurrences.set(key, occurrence)
      groups.push({ key: `${key}-${occurrence}`, label: labelFor(key), rows: [row] })
      previousKey = key
    }
  }
  return groups
}

function prioritySize(row: CardLine, weekStart: number, tomorrow: number) {
  if (row.favorite) return 'large'
  const stamp = row.last_at ? new Date(row.last_at).getTime() : NaN
  return row.state === 'open' || (stamp >= weekStart && stamp < tomorrow) ? 'medium' : 'small'
}

function priorityBands(rows: CardLine[], weekStart: number, tomorrow: number) {
  const tracks = (weights: number[]) =>
    weights.map(weight => `minmax(var(--priority-tile-min, 0px), ${weight}fr)`).join(' ')
  return Array.from({ length: Math.ceil(rows.length / PRIORITY_BAND_SIZE) }, (_, index) => {
    const start = index * PRIORITY_BAND_SIZE
    const tiles = rows.slice(start, start + PRIORITY_BAND_SIZE)
    const weights = tiles.map(row => PRIORITY_WEIGHTS[prioritySize(row, weekStart, tomorrow)])
    const maxWeight = Math.max(...weights)
    const uniqueLargest = weights.indexOf(maxWeight) === weights.lastIndexOf(maxWeight)
    const featured = tiles.length === PRIORITY_BAND_SIZE && uniqueLargest ? weights.indexOf(maxWeight) : -1
    const stackWeight = Math.max(...weights.filter((_, position) => position !== featured))
    const stacked = featured === 0 ? [maxWeight, stackWeight] : [stackWeight, maxWeight]
    const style = {
      '--priority-tracks': tracks(weights),
      '--priority-stack-tracks': tracks(stacked),
    } as CSSProperties
    return { tiles, featured: featured < 0 ? undefined : featured + 1, style }
  })
}

function CardsEmpty({ filtered, onReset }: { filtered: boolean; onReset: () => void }) {
  const Icon = filtered ? SearchX : Inbox
  return <div className="cards-empty">
    <div className="cards-empty-icon"><Icon aria-hidden="true" /></div>
    {filtered ? <>
      <p>조건에 맞는 카드 없음</p>
      <Button type="button" variant="outline" size="sm" onClick={onReset}>거르기 지우기</Button>
    </> : <p>아직 만든 스레드 카드가 없습니다(AI 정리 시간대나 "지금 AI 정리"로 만들어집니다)</p>}
  </div>
}

function EvidenceLink({ mid, quote }: { mid: number; quote: string }) {
  return <a className="cards-evidence" href={`/mail/${mid}#${new URLSearchParams({ find: quote })}`} target="_blank" rel="noopener noreferrer">{quote}</a>
}

const PARTICIPANTS_SHOWN = 5

function spokenDay(value: string, base?: string): string {
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  const b = base ? new Date(base) : null
  const sameYear = b !== null && !Number.isNaN(b.getTime()) && b.getFullYear() === d.getFullYear()
  return `${sameYear ? '' : `${d.getFullYear()}년 `}${d.getMonth() + 1}월 ${d.getDate()}일`
}

/** 기간과 메일 수를 한 문장으로 쓴다(사람 탭과 같은 말투). */
function threadStory(card: CardDetail): string {
  const first = card.first_at
  const last = card.last_at
  const sameDay = first && last && new Date(first).toDateString() === new Date(last).toDateString()
  const when = !first ? '' : sameDay || !last ? `${spokenDay(first)}에 ` : `${spokenDay(first)}부터 ${spokenDay(last, first)}까지 `
  const base = `${when}메일 ${card.mail_count}통이 오갔습니다.`
  const after = card.mails.filter(mail => mail.after_card).length
  return after > 0 ? `${base} 그중 ${after}통은 카드를 만든 뒤에 왔습니다.` : base
}

function ThreadTimeline({ card, onPick }: { card: CardDetail; onPick: (mailId: number) => void }) {
  const grouped = bucketTimes(card.mails.flatMap(mail => mail.sent_at ? [{ at: mail.sent_at, extra: mail.after_card, ref: mail.mail_id }] : []))
  if (!grouped || grouped.buckets.length < 3) return null
  const unit = { day: '하루', week: '한 주', month: '한 달' }[grouped.unit]
  const when = { day: '그날', week: '그 주', month: '그달' }[grouped.unit]
  const after = card.mails.some(mail => mail.after_card)
  return <TimeStrip
    key={card.thread_id}
    buckets={grouped.buckets}
    ticks={grouped.ticks}
    label={`${unit} 단위로 이 스레드에 오간 메일 수. 막대를 누르면 그 기간의 첫 메일로 갑니다.`}
    caption={`막대 하나는 ${unit}, 높이는 ${when} 메일 수입니다.${after ? ' 호박색은 카드를 만든 뒤 온 메일입니다.' : ''} 막대를 누르면 ${when} 첫 메일로 갑니다.`}
    onPick={bucket => { const ref = grouped.buckets.find(b => b.key === bucket.key)?.ref; if (ref) onPick(ref) }}
  />
}

function Participants({ people }: { people: Person[] }) {
  const [open, setOpen] = useState(false)
  const names = people.map(person => person.name || person.address || '').filter(Boolean)
  if (names.length === 0) return null
  const shown = open ? names : names.slice(0, PARTICIPANTS_SHOWN)
  const hidden = names.length - shown.length
  return <p className="cards-participants">
    <span className="cards-participants-label">참여자</span>
    <span>{shown.join(', ')}</span>
    {hidden > 0 && <button type="button" className="cards-participants-more" onClick={() => setOpen(true)}>외 {hidden}명 보기</button>}
  </p>
}

function CardReading({ selected, onBack, onOpenMail }: { selected: number; onBack?: () => void; onOpenMail: (mid: number) => void }) {
  const [card, setCard] = useState<CardDetail | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    void request<CardDetail>(`/cards/${selected}`, undefined, controller.signal)
      .then(value => { if (!controller.signal.aborted) setCard(value) })
      .catch(e => { if (!controller.signal.aborted) setError(String(e)) })
    return () => controller.abort()
  }, [selected])

  // 시간 막대를 누르면 그 기간의 첫 메일로 스크롤하고 키보드 초점도 옮긴다.
  const jumpToMail = (mid: number) => {
    const link = document.getElementById(`card-mail-${mid}`)?.querySelector('a')
    if (!link) return
    const smooth = !window.matchMedia('(prefers-reduced-motion: reduce)').matches
    link.scrollIntoView({ block: 'center', behavior: smooth ? 'smooth' : 'auto' })
    link.focus({ preventScroll: true })
    link.closest('li')?.classList.add('cards-mail-picked')
    window.setTimeout(() => link.closest('li')?.classList.remove('cards-mail-picked'), 1600)
  }
  const openMail = (event: MouseEvent<HTMLAnchorElement>, mid: number) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    onOpenMail(mid)
  }
  return <>
    {onBack && <div className="reading-actions"><button type="button" className="mailbox-back" onClick={onBack}>목록으로</button></div>}
    {error && <p role="alert" className="error">{error}</p>}
    {!card && !error && <p role="status" className="muted">스레드 카드를 읽고 있습니다.</p>}
    {card && <article className="card cards-detail">
      <p className="cards-ai-notice">AI가 만든 카드입니다. 원문과 다를 수 있습니다</p>
      <header>
        <h3>{card.subject}</h3>
        <p className="cards-story">{threadStory(card)}</p>
        <ThreadTimeline card={card} onPick={jumpToMail} />
        <Participants key={card.thread_id} people={card.participants} />
        {/* 만든 모델은 마우스를 올릴 때만 보인다(2026-11-26 e2e: 모델 전체 이름과 초 단위 시각이 늘 보였다). */}
        <p className="muted cards-made" title={card.model ? `만든 모델: ${card.model}` : undefined}>{card.method === 'llm' ? 'AI가' : '규칙으로'} <time dateTime={card.created_at}>{new Date(card.created_at).toLocaleString('ko-KR', { dateStyle: 'medium', timeStyle: 'short' })}</time>에 만듦</p>
        {card.status === 'failed' && <p><span className="cards-state cards-failed">카드 실패</span></p>}
        {card.format >= 2 && card.reflected < card.total && <p className="hint">{card.total}통 중 {card.reflected}통 반영</p>}
        {card.format < 2 && card.new_mails > 0 && !card.mails.some(mail => mail.after_card) && <p className="hint">카드 이후 새 메일 {card.new_mails}통</p>}
        {card.truncated && <p className="hint">{card.format >= 2 ? '본문 일부만 본 메일이 있음' : '일부 메일만 보고 만든 카드'}</p>}
      </header>
      {card.summary && <section><h4>요약</h4><p>{card.summary}</p></section>}
      {card.format >= 2 ? (
        <IssueList key={card.thread_id} threadId={card.thread_id} issues={card.issues} />
      ) : (
        <>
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
        </>
      )}
      <section>
        <h4>메일</h4>
        <ul className="cards-mails">{card.mails.map(mail => <li key={mail.mail_id} id={`card-mail-${mail.mail_id}`}>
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
      {card.format < 2 && (Object.keys(KINDS) as Kind[]).map(kind => {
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

function FavoriteButton({ row, disabled, onToggle }: { row: CardLine; disabled: boolean; onToggle: (row: CardLine) => void }) {
  const action = row.favorite ? '즐겨찾기 해제' : '즐겨찾기 추가'
  return <Button type="button" variant="ghost" size="icon-sm" className="cards-star"
    id={`card-favorite-${row.thread_id}`} aria-label={`${row.subject} 즐겨찾기`} aria-pressed={row.favorite} title={action}
    disabled={disabled} onClick={() => onToggle(row)}>
    <Star aria-hidden="true" />
  </Button>
}

export function CardsView({ onOpenMail }: { onOpenMail: (mid: number) => void }) {
  return <QaRoot><CardsContent onOpenMail={onOpenMail} /></QaRoot>
}

function CardsContent({ onOpenMail }: { onOpenMail: (mid: number) => void }) {
  const [params, setParams] = useState(readFilters)
  const [selected, setSelected] = useState(selectedThread)
  const [result, setResult] = useState<ListResult | null>(null)
  const [moreError, setMoreError] = useState('')
  const [favoriteError, setFavoriteError] = useState('')
  const [savingFavorite, setSavingFavorite] = useState(false)
  const [retry, setRetry] = useState(0)
  const [boardDay, setBoardDay] = useState(() => localMidnight(new Date()))
  const list = useRef<HTMLDivElement>(null)
  const sentinel = useRef<HTMLDivElement>(null)
  const panelClose = useRef<HTMLButtonElement>(null)
  const viewTrigger = useRef<HTMLButtonElement>(null)
  const nextRequest = useRef<AbortController | null>(null)
  const favoriteRefresh = useRef<FavoriteRefresh | null>(null)
  const restoreList = useRef<{ top: number; focusId: string | null } | null>(null)
  const isMobile = useIsMobile()
  const viewParam = params.get('view')
  const timeline = isTimelineView(viewParam)
  const view = viewParam === 'list' || viewParam === 'graph' || timeline ? viewParam : 'board'
  const board = view === 'board'
  const panelView = view !== 'list'
  const sort = params.get('sort') === 'open' ? 'open' : 'recent'
  const useDateGroups = timeline || (board && sort === 'recent')
  const query = cardQuery(params)
  const current = result?.query === query ? result : null
  const page = current?.page
  const items = page?.items ?? []
  const states = params.getAll('state')
  const failed = params.get('failed') === '1'

  useEffect(() => {
    if (!useDateGroups) return
    let timer: number | undefined
    const refreshDay = () => {
      const now = new Date()
      setBoardDay(localMidnight(now))
      window.clearTimeout(timer)
      timer = window.setTimeout(refreshDay, localMidnight(now, 1) - now.getTime())
    }
    refreshDay()
    window.addEventListener('focus', refreshDay)
    return () => {
      window.clearTimeout(timer)
      window.removeEventListener('focus', refreshDay)
    }
  }, [useDateGroups])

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
    const refresh = favoriteRefresh.current
    const preserve = refresh?.query === query ? refresh : null
    const load = async () => {
      setMoreError('')
      try {
        let value = await fetchCardPage(query, controller.signal)
        const items = [...value.items]
        // A changed favorite can cross page boundaries, so start with fresh cursors.
        while (preserve && items.length < preserve.count && value.next_cursor) {
          value = await fetchCardPage(query, controller.signal, value.next_cursor)
          items.push(...value.items)
        }
        if (controller.signal.aborted) return
        if (preserve) restoreList.current = { top: list.current?.scrollTop ?? 0, focusId: preserve.focusId }
        else list.current?.scrollTo(0, 0)
        setResult({ query, page: { ...value, items } })
      } catch (error) {
        if (!controller.signal.aborted) setResult({ query, error: String(error) })
      } finally {
        if (refresh && !controller.signal.aborted) {
          favoriteRefresh.current = null
          setSavingFavorite(false)
        }
      }
    }
    const timer = window.setTimeout(() => void load(), refresh ? 0 : 180)
    return () => {
      window.clearTimeout(timer)
      controller.abort()
      nextRequest.current?.abort()
      nextRequest.current = null
    }
  }, [query, retry])

  useLayoutEffect(() => {
    const restore = restoreList.current
    if (!restore) return
    restoreList.current = null
    list.current?.scrollTo(0, restore.top)
    const focused = document.activeElement
    if (restore.focusId && (focused === document.body || focused?.id === restore.focusId)) {
      const target = document.getElementById(restore.focusId) ?? list.current
      target?.focus({ preventScroll: true })
    }
  }, [result])

  const loadNext = useCallback(async () => {
    if (!page?.next_cursor || nextRequest.current || savingFavorite) return
    const controller = new AbortController()
    nextRequest.current = controller
    try {
      const value = await fetchCardPage(query, controller.signal, page.next_cursor)
      if (!controller.signal.aborted) {
        setResult(old => old === current ? { query, page: { ...value, items: [...page.items, ...value.items] } } : old)
        setMoreError('')
      }
    } catch (e) {
      if (!controller.signal.aborted) setMoreError(String(e))
    } finally {
      if (nextRequest.current === controller) nextRequest.current = null
    }
  }, [current, page, query, savingFavorite])

  useEffect(() => {
    if (!page?.next_cursor || moreError || !sentinel.current || !list.current) return
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) void loadNext()
    }, { root: list.current, rootMargin: '96px' })
    observer.observe(sentinel.current)
    return () => observer.disconnect()
  }, [view, loadNext, moreError, page?.next_cursor])

  const select = (id: number | null) => { setSelected(id); writeURL(params, id) }
  const apply = (next: URLSearchParams) => {
    if (cardQuery(next) !== query) {
      nextRequest.current?.abort()
      nextRequest.current = null
      setMoreError('')
    }
    setParams(next)
    writeURL(next, selected)
  }
  const toggleState = (state: State) => {
    const next = new URLSearchParams(params)
    if (states.includes(state)) next.delete('state', state)
    else next.append('state', state)
    apply(next)
  }

  const changeParam = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    if (value) next.set(key, value)
    else next.delete(key)
    apply(next)
  }
  const resetFilters = () => {
    const next = new URLSearchParams(params)
    for (const key of ['q', 'state', 'failed']) next.delete(key)
    apply(next)
  }
  const toggleFavorite = async (row: CardLine) => {
    const starId = `card-favorite-${row.thread_id}`
    const focusId = document.activeElement?.id === starId ? starId : null
    setSavingFavorite(true)
    setFavoriteError('')
    nextRequest.current?.abort()
    nextRequest.current = null
    try {
      await request(`/cards/${row.thread_id}/favorite`, { favorite: !row.favorite }, undefined, 'PUT')
      favoriteRefresh.current = { query, count: items.length, focusId }
      setRetry(value => value + 1)
    } catch (error) {
      setFavoriteError(`즐겨찾기를 저장하지 못했습니다. ${String(error)}`)
      setSavingFavorite(false)
    }
  }
  const closeDetail = () => {
    select(null)
    window.requestAnimationFrame(() => {
      const previous = panelView ? list.current?.querySelector<HTMLButtonElement>(`#card-row-${selected}`) : null
      const target = previous ?? list.current
      target?.focus({ preventScroll: true })
    })
  }
  const reading = selected ? <CardReading key={selected} selected={selected} onOpenMail={onOpenMail}
    onBack={panelView ? undefined : closeDetail} /> : null
  const closeButton = <Button type="button" variant="ghost" size="icon" ref={panelClose} aria-label="상세 닫기" onClick={closeDetail}><X /></Button>
  const favoriteItems = items.filter(row => row.favorite)
  const normalItems = items.filter(row => !row.favorite)
  const groups = board ? groupBoardCards(normalItems, sort, boardDay) : []
  const feedGroups = view === 'feed' ? groupFeedCards(items, boardDay) : []
  const weekStart = localMidnight(new Date(boardDay), -6)
  const tomorrow = localMidnight(new Date(boardDay), 1)
  const packedBands = view === 'priority' ? priorityBands(items, weekStart, tomorrow) : []
  const groupTitle = sort === 'recent' ? '최근 메일 순' : '미결 우선'
  const GroupIcon = sort === 'recent' ? History : ListFilter
  const cardTile = (row: CardLine) => {
    const id = `card-row-${row.thread_id}`
    const description = `${id}-state${row.summary ? ` ${id}-summary` : ''} ${id}-meta`
    const size = view === 'priority' ? prioritySize(row, weekStart, tomorrow) : undefined
    return <article className="cards-note" key={row.thread_id} data-favorite={row.favorite} data-state={row.state}
      data-size={size}>
      <button className="cards-note-main" type="button" id={id} aria-label={row.subject} aria-describedby={description}
        aria-expanded={row.thread_id === selected}
        aria-controls={row.thread_id === selected ? 'cards-details-panel' : undefined}
        onClick={event => {
          select(row.thread_id)
          if (event.detail === 0 && !isMobile) window.requestAnimationFrame(() => panelClose.current?.focus())
        }}>
        <span className="cards-note-states" id={`${id}-state`}>
          <StateBadge state={row.state} />
          {row.status === 'failed' && <span className="cards-state cards-failed">카드 실패</span>}
        </span>
        <span className="cards-note-heading" title={row.subject}>{row.subject}</span>
        {row.summary && <span className="cards-note-summary" id={`${id}-summary`}>{row.summary}</span>}
        <span className="cards-note-meta" id={`${id}-meta`}>
          <span><Mail aria-hidden="true" />메일 {row.mail_count}통</span>
          <MailDate date={row.last_at} showTime={view === 'feed'} />
        </span>
      </button>
      <FavoriteButton row={row} disabled={savingFavorite} onToggle={toggleFavorite} />
    </article>
  }

  const favoriteSection = favoriteItems.length > 0 && <section aria-label="즐겨찾기" className="cards-favorite-section">
    <h3><Star aria-hidden="true" />즐겨찾기</h3>
    <div className="cards-grid">{favoriteItems.map(cardTile)}</div>
  </section>
  const panelNames = { board: '스레드 카드 보드', graph: '스레드 연결 그래프', priority: '스레드 중요도', feed: '스레드 피드' }
  const panelName = panelView ? panelNames[view] : undefined

  return <div className="cards-screen">
    <SidebarProvider className="cards-sidebar-provider min-h-0">
    <CardsSidebar view={view} onSelect={next => changeParam('view', next === 'board' ? '' : next)}
      onMobileCloseAutoFocus={event => {
        event.preventDefault()
        const target = selected && panelView ? panelClose.current : viewTrigger.current
        target?.focus({ preventScroll: true })
      }} />
    <div className="cards-workspace">
    <header className="cards-controls">
      <SidebarTrigger ref={viewTrigger} className="min-[900px]:hidden" aria-label="스레드 카드 보기 열기" />
      <h2 className="cards-title"><StickyNote aria-hidden="true" />스레드 카드</h2>
      {timeline ? <span className="cards-timeline-order"><History aria-hidden="true" />최근 메일 순</span> :
      <label className="cards-sort"><span>정렬</span>
        <select aria-label="정렬" value={sort} onChange={event => changeParam('sort', event.target.value === 'open' ? 'open' : '')}>
          <option value="recent">최근 메일 순</option>
          <option value="open">미결 우선</option>
        </select>
      </label>}
    </header>
    <section className={panelView ? 'cards-board-layout' : `mailbox-layout${selected ? ' reading' : ''}`}
      data-detail-open={panelView && !!selected && !isMobile}
      onKeyDown={event => {
        if (panelView && selected && !isMobile && event.key === 'Escape') closeDetail()
      }}>
    <section className="mailbox-left" aria-label="스레드 카드 거르기와 목록">
      <div className="mailbox-toolbar">
        <label className="cards-search">
          <Search aria-hidden="true" />
          <Input className="pl-9" aria-label="빠른 거르기" placeholder="제목·요약 검색" value={params.get('q') ?? ''} maxLength={200}
            onChange={event => changeParam('q', event.target.value)} />
        </label>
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
      {favoriteError && <p role="alert" className="error">{favoriteError}</p>}
      {!current && <p role="status" className="muted">카드 목록을 읽고 있습니다.</p>}
      {current?.error && <p role="alert" className="error">{current.error} <button type="button" onClick={() => setRetry(i => i + 1)}>다시 시도</button></p>}
      {page && items.length === 0 && <CardsEmpty filtered={page.has_cards} onReset={resetFilters} />}
      {panelView ? <div key={view} className="cards-board-scroll" data-view={view}
        ref={list} role="region" aria-label={panelName} tabIndex={-1}>
        {view === 'graph' && <CardsGraph threads={items} selected={selected} renderNode={cardTile} />}
        {view === 'priority' && <div className="cards-priority-layout">
          <p className="cards-view-explanation">즐겨찾기는 크게, 미결이거나 최근 7일 내 메일이 온 카드는 중간 크기로 표시합니다.</p>
          <div className="cards-priority-grid">
            {packedBands.map(({ tiles, featured, style }) =>
              <div key={tiles[0].thread_id} className="cards-priority-band" data-featured={featured} style={style}>
                {tiles.map(cardTile)}
              </div>
            )}
          </div>
        </div>}
        {view === 'feed' && <div className="cards-feed">
          {feedGroups.map(({ key, label, rows }) => <section aria-label={label} className="cards-feed-day" key={key}>
            <h3>{label}</h3>
            <div className="cards-feed-items">{rows.map(cardTile)}</div>
          </section>)}
        </div>}
        {board && favoriteSection}
        {groups.length > 0 && <section aria-label={groupTitle} className="cards-general-section">
          <h3><GroupIcon aria-hidden="true" />{groupTitle}</h3>
          {groups.map(({ key, label, rows }) => <section aria-label={label} className="cards-group" key={key}>
            {groups.length > 1 && <h4>{label}</h4>}
            <div className="cards-grid">{rows.map(cardTile)}</div>
          </section>)}
        </section>}
        <div ref={sentinel} className="mailbox-sentinel" />
      </div> : <div className="mailbox-list cards-list" ref={list} role="grid" aria-label="스레드 카드 목록" tabIndex={0}
        aria-activedescendant={items.some(row => row.thread_id === selected) ? `card-row-${selected}` : undefined}
        onKeyDown={event => {
          if (event.target !== event.currentTarget || items.length === 0 || !['ArrowDown', 'ArrowUp'].includes(event.key)) return
          event.preventDefault()
          const index = items.findIndex(row => row.thread_id === selected)
          const down = event.key === 'ArrowDown'
          const next = index === -1 ? (down ? 0 : items.length - 1) : Math.max(0, Math.min(items.length - 1, index + (down ? 1 : -1)))
          const id = items[next].thread_id
          select(id)
          list.current?.querySelector(`#card-row-${id}`)?.scrollIntoView({ block: 'nearest' })
        }}>
        {items.map(row => <div role="row" aria-selected={row.thread_id === selected} className="cards-list-row"
          key={row.thread_id} id={`card-row-${row.thread_id}`} data-favorite={row.favorite}>
          <div role="gridcell" className="mailbox-row" onClick={() => {
          list.current?.focus({ preventScroll: true })
          select(row.thread_id)
        }}>
          <MailListContent className="cards-list-content" subject={row.subject} date={row.last_at} preview={row.summary} details={<>
            <span>메일 {row.mail_count}통</span>
            <StateBadge state={row.state} />
            <span>항목 {Object.values(row.counts).reduce((total, count) => total + count, 0)}개</span>
            {row.status === 'failed' && <span className="cards-state cards-failed">카드 실패</span>}
          </>} />
          </div>
          <div role="gridcell"><FavoriteButton row={row} disabled={savingFavorite} onToggle={toggleFavorite} /></div>
        </div>)}
        <div ref={sentinel} className="mailbox-sentinel" />
      </div>}
      {moreError && <p role="alert" className="error">{moreError}</p>}
      {page?.next_cursor && <button type="button" className="cards-more" onClick={() => void loadNext()}>50줄 더 보기</button>}
    </section>
    {panelView ? (
      isMobile ? <Sheet open={!!selected} onOpenChange={open => { if (!open) closeDetail() }}>
        <SheetContent id="cards-details-panel" className="w-full gap-0 sm:max-w-none" showCloseButton={false} aria-describedby={undefined}
          onCloseAutoFocus={event => event.preventDefault()}>
          <div className="cards-panel-bar"><SheetTitle>스레드 카드 상세</SheetTitle>{closeButton}</div>
          <div className="cards-panel-body">{reading}</div>
        </SheetContent>
      </Sheet> : selected && <section className="cards-panel" id="cards-details-panel" aria-label="스레드 카드 상세">
        <div className="cards-panel-bar"><h3>스레드 카드 상세</h3>{closeButton}</div>
        <div className="cards-panel-body">{reading}</div>
      </section>
    ) : <section className="mailbox-reading" aria-label="스레드 카드 상세">
      {reading ?? <p className="muted mailbox-placeholder">목록에서 스레드 카드를 선택하세요.</p>}
    </section>}
    </section>
    </div>
    </SidebarProvider>
  </div>
}
