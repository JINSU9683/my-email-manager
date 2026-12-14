import { useCallback, useEffect, useRef, useState } from 'react'
import { request } from './http.ts'
import './people.css'

type SortKey = 'direct' | 'name' | 'recent'

type PersonSummary = {
  address: string
  name: string
  org: string
  dept: string
  title: string
  direct: number
  sent: number
  detail: boolean
}

type HistoryRow = {
  start: string
  end: string | null
  name: string
  team: string
  title: string
}

type ThreadLine = {
  thread_id: number
  title: string
  start: string
  end: string
  has_card: boolean
  role: string | null
}

type PersonCard = {
  summary: PersonSummary
  first: string
  last: string
  thread_count: number
  history: HistoryRow[]
  work_summary: string[] | null
  threads: ThreadLine[]
}

type PersonMail = {
  id: number
  subject: string
  at: string
  direction: 'sent' | 'received'
}

type PeoplePage = { items: PersonSummary[]; next: string | null }
type MailsPage = { items: PersonMail[]; next: string | null }

const INITIAL_THREADS = 15

function hashAddress(): string | null {
  const m = /^#people\/(.+)$/.exec(window.location.hash)
  if (!m) return null
  try {
    return decodeURIComponent(m[1]).trim().toLowerCase() || null
  } catch {
    return m[1].trim().toLowerCase() || null
  }
}

function writeHash(address: string | null) {
  const next = address ? `#people/${encodeURIComponent(address)}` : '#people'
  if (window.location.hash !== next) {
    window.history.replaceState(null, '', `${window.location.pathname}${next}`)
  }
}

function formatRange(start: string, end: string | null): string {
  if (!start && !end) return ''
  if (end === null) return `${start} ~`
  if (!end || start === end) return start
  return `${start} ~ ${end}`
}

function affiliation(p: PersonSummary): string {
  return [p.org, p.dept, p.title].filter(Boolean).join(' · ')
}

type DetailState = {
  address: string | null
  card: PersonCard | null
  mails: PersonMail[]
  mailsNext: string | null
  error: string
}

export function PeopleView({
  onOpenMailbox,
}: {
  onOpenMailbox: (address: string) => void
}) {
  const [q, setQ] = useState('')
  const [sort, setSort] = useState<SortKey>('direct')
  const [items, setItems] = useState<PersonSummary[]>([])
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const [listBusy, setListBusy] = useState(false)
  const [listError, setListError] = useState('')

  const [selected, setSelected] = useState<string | null>(hashAddress)
  const [detail, setDetail] = useState<DetailState>({
    address: null,
    card: null,
    mails: [],
    mailsNext: null,
    error: '',
  })
  const [expandedFor, setExpandedFor] = useState<string | null>(null)
  const [mailsBusy, setMailsBusy] = useState(false)
  const listGen = useRef(0)
  const cardGen = useRef(0)

  const cardBusy = Boolean(selected && detail.address !== selected)
  const card = selected && detail.address === selected ? detail.card : null
  const cardError = selected && detail.address === selected ? detail.error : ''
  const mails = selected && detail.address === selected ? detail.mails : []
  const mailsNext = selected && detail.address === selected ? detail.mailsNext : null
  const expanded = Boolean(selected && expandedFor === selected)

  useEffect(() => {
    const sync = () => setSelected(hashAddress())
    window.addEventListener('hashchange', sync)
    window.addEventListener('popstate', sync)
    return () => {
      window.removeEventListener('hashchange', sync)
      window.removeEventListener('popstate', sync)
    }
  }, [])

  useEffect(() => {
    let live = true
    const id = ++listGen.current
    const timer = window.setTimeout(() => {
      setListBusy(true)
      setListError('')
      const params = new URLSearchParams({ sort })
      if (q.trim()) params.set('q', q.trim())
      void request<PeoplePage>(`/people?${params}`)
        .then((page) => {
          if (!live || listGen.current !== id) return
          setItems(page.items)
          setNextCursor(page.next)
        })
        .catch((e: unknown) => {
          if (live && listGen.current === id) setListError(String(e))
        })
        .finally(() => {
          if (live && listGen.current === id) setListBusy(false)
        })
    }, 150)
    return () => {
      live = false
      window.clearTimeout(timer)
    }
  }, [q, sort])

  const loadMorePeople = useCallback(async () => {
    if (!nextCursor || listBusy) return
    const id = listGen.current
    setListBusy(true)
    try {
      const params = new URLSearchParams({ sort, cursor: nextCursor })
      if (q.trim()) params.set('q', q.trim())
      const page = await request<PeoplePage>(`/people?${params}`)
      if (listGen.current === id) {
        setItems((prev) => [...prev, ...page.items])
        setNextCursor(page.next)
      }
    } catch (e: unknown) {
      if (listGen.current === id) setListError(String(e))
    } finally {
      if (listGen.current === id) setListBusy(false)
    }
  }, [nextCursor, listBusy, sort, q])

  useEffect(() => {
    if (!selected) return
    let live = true
    const target = selected
    const id = ++cardGen.current
    const encoded = encodeURIComponent(target)
    void Promise.all([
      request<PersonCard>(`/people/${encoded}`),
      request<MailsPage>(`/people/${encoded}/mails`),
    ])
      .then(([personCard, mailPage]) => {
        if (!live || cardGen.current !== id) return
        setDetail({
          address: target,
          card: personCard,
          mails: mailPage.items,
          mailsNext: mailPage.next,
          error: '',
        })
      })
      .catch((e: unknown) => {
        if (!live || cardGen.current !== id) return
        setDetail({
          address: target,
          card: null,
          mails: [],
          mailsNext: null,
          error: String(e),
        })
      })
    return () => {
      live = false
    }
  }, [selected])

  const loadMoreMails = useCallback(async () => {
    if (!selected || !mailsNext || mailsBusy) return
    const id = cardGen.current
    const target = selected
    setMailsBusy(true)
    try {
      const page = await request<MailsPage>(
        `/people/${encodeURIComponent(target)}/mails?cursor=${encodeURIComponent(mailsNext)}`,
      )
      if (cardGen.current === id) {
        setDetail((prev) =>
          prev.address === target
            ? { ...prev, mails: [...prev.mails, ...page.items], mailsNext: page.next }
            : prev,
        )
      }
    } finally {
      if (cardGen.current === id) setMailsBusy(false)
    }
  }, [selected, mailsNext, mailsBusy])

  const choose = (address: string) => {
    setSelected(address)
    writeHash(address)
  }

  const showNameColumn = Boolean(
    card && new Set(card.history.map((r) => r.name).filter(Boolean)).size > 1,
  )
  const visibleThreads = card
    ? expanded
      ? card.threads
      : card.threads.slice(0, INITIAL_THREADS)
    : []
  const hiddenCount = card ? Math.max(0, card.threads.length - INITIAL_THREADS) : 0

  return (
    <div className="people-layout">
      <aside className="people-list-pane" aria-label="사람 목록">
        <div className="people-controls">
          <input
            type="search"
            aria-label="사람 검색"
            placeholder="이름·팀·직책·주소 검색"
            value={q}
            onChange={(e) => setQ(e.target.value)}
          />
          <label className="people-sort">
            <span>정렬</span>
            <select
              aria-label="정렬"
              value={sort}
              onChange={(e) => setSort(e.target.value as SortKey)}
            >
              <option value="direct">나에게 직접 보낸 수</option>
              <option value="recent">최근 메일 순</option>
              <option value="name">이름 순</option>
            </select>
          </label>
        </div>

        {listError && (
          <p className="error" role="alert">
            {listError}
          </p>
        )}

        <ul className="people-list">
          {items.map((person) => {
            const sub = [person.dept || person.org, person.title].filter(Boolean).join(' ')
            const active = selected === person.address
            return (
              <li key={person.address}>
                <button
                  type="button"
                  className={active ? 'people-row active' : 'people-row'}
                  aria-current={active ? 'true' : undefined}
                  onClick={() => choose(person.address)}
                >
                  <div className="people-row-main">
                    <span className="people-row-name">{person.name}</span>
                    {person.detail && <span className="people-badge">상세</span>}
                  </div>
                  <div className="people-row-sub">
                    <span className="people-row-affil">{sub || person.address}</span>
                    <span className="people-row-count" title={`나에게 직접 ${person.direct}통 / 보낸 메일 ${person.sent}통`}>
                      {person.direct}
                    </span>
                  </div>
                </button>
              </li>
            )
          })}
        </ul>

        {!listBusy && items.length === 0 && !listError && (
          <p className="muted people-empty">조건에 맞는 사람이 없습니다.</p>
        )}

        {nextCursor && (
          <div className="people-more">
            <button type="button" disabled={listBusy} onClick={() => void loadMorePeople()}>
              {listBusy ? '불러오는 중…' : '더 불러오기'}
            </button>
          </div>
        )}
      </aside>

      <section className="people-detail-pane" aria-label="인물 카드">
        {!selected && (
          <p className="muted people-empty">왼쪽 목록에서 사람을 선택하면 인물 카드와 주고받은 메일이 보입니다.</p>
        )}
        {cardBusy && <p className="muted">인물 카드를 읽고 있습니다…</p>}
        {cardError && (
          <p className="error" role="alert">
            {cardError}
          </p>
        )}
        {card && !cardBusy && (
          <>
            <header className="card people-header">
              <div className="people-header-top">
                <h3>
                  {card.summary.name}
                  {affiliation(card.summary) && (
                    <span className="people-header-affil"> · {affiliation(card.summary)}</span>
                  )}
                </h3>
                {card.summary.detail && <span className="people-badge">상세 카드</span>}
              </div>
              <p className="people-address">{card.summary.address}</p>
              <p className="muted people-stats">
                함께한 기간 {formatRange(card.first, card.last)} · 보낸 메일 {card.summary.sent}통(나에게 직접{' '}
                {card.summary.direct}통) · 스레드 {card.thread_count}개
              </p>
            </header>

            {card.history.length > 0 && (
              <section className="card people-section">
                <h4>이력</h4>
                <div className="table-scroll">
                  <table className="list people-history-table">
                    <thead>
                      <tr>
                        <th>기간</th>
                        {showNameColumn && <th>이름</th>}
                        <th>팀</th>
                        <th>직책</th>
                      </tr>
                    </thead>
                    <tbody>
                      {card.history.map((row, idx) => (
                        <tr key={`${row.start}-${row.end ?? 'now'}-${idx}`}>
                          <td className="people-period">{formatRange(row.start, row.end)}</td>
                          {showNameColumn && <td>{row.name}</td>}
                          <td>{row.team}</td>
                          <td>{row.title}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}

            {card.work_summary && card.work_summary.length > 0 && (
              <section className="card people-section">
                <h4>업무 요약</h4>
                <ul className="people-summary-list">
                  {card.work_summary.map((line, idx) => (
                    <li key={idx}>{line}</li>
                  ))}
                </ul>
              </section>
            )}

            <section className="card people-section">
              <h4>함께한 스레드 ({card.threads.length})</h4>
              {card.threads.length === 0 ? (
                <p className="muted">보낸 메일이 있는 스레드가 없습니다.</p>
              ) : (
                <>
                  <div className="table-scroll">
                    <table className="list people-threads-table">
                      <thead>
                        <tr>
                          <th>기간</th>
                          <th>스레드</th>
                          {card.summary.detail && <th>역할</th>}
                        </tr>
                      </thead>
                      <tbody>
                        {visibleThreads.map((t) => (
                          <tr key={t.thread_id}>
                            <td className="people-period">{formatRange(t.start, t.end)}</td>
                            <td>
                              {t.has_card ? (
                                <a href={`#cards/${t.thread_id}`}>{t.title}</a>
                              ) : (
                                <span>{t.title}</span>
                              )}
                            </td>
                            {card.summary.detail && <td>{t.role ?? ''}</td>}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {hiddenCount > 0 && !expanded && (
                    <div className="people-more">
                      <button type="button" onClick={() => setExpandedFor(selected)}>
                        더 보기 ({hiddenCount}개)
                      </button>
                    </div>
                  )}
                </>
              )}
            </section>

            <section className="card people-section">
              <div className="people-mails-header">
                <h4>주고받은 메일</h4>
                <a
                  className="people-mailbox-link"
                  href={`/?participant=${encodeURIComponent(card.summary.address)}#mail`}
                  onClick={(e) => {
                    if (!e.metaKey && !e.ctrlKey && !e.shiftKey) {
                      e.preventDefault()
                      onOpenMailbox(card.summary.address)
                    }
                  }}
                >
                  메일함에서 모두 보기
                </a>
              </div>
              {mails.length === 0 ? (
                <p className="muted">주고받은 대상 메일이 없습니다.</p>
              ) : (
                <>
                  <ul className="people-mails-list">
                    {mails.map((m) => (
                      <li key={m.id} className="people-mail-row">
                        <span
                          className={
                            m.direction === 'sent'
                              ? 'people-dir people-dir-sent'
                              : 'people-dir people-dir-received'
                          }
                        >
                          {m.direction === 'sent' ? '보냄' : '받음'}
                        </span>
                        <span className="date">{m.at ? m.at.slice(0, 10) : ''}</span>
                        <a href={`#mail/${m.id}`}>{m.subject}</a>
                      </li>
                    ))}
                  </ul>
                  {mailsNext && (
                    <div className="people-more">
                      <button type="button" disabled={mailsBusy} onClick={() => void loadMoreMails()}>
                        {mailsBusy ? '불러오는 중…' : '메일 더 보기'}
                      </button>
                    </div>
                  )}
                </>
              )}
            </section>
          </>
        )}
      </section>
    </div>
  )
}
