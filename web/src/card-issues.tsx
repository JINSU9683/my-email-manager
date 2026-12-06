import { useCallback, useRef, useState } from 'react'
import { request } from './http.ts'
import { MailDate } from './mail-list.tsx'
import './card-issues.css'

export type CardIssueItem = {
  no: string
  kind: 'decision' | 'action' | 'open_point' | 'fact'
  text: string
  mail_id: number
  owner: string
  due: string
  direction: '' | 'mine' | 'waiting' | 'others'
  state: string
  replaces: string | null
  superseded_by: string | null
}

export type CardHistory = {
  seq: number
  status: string
  reason: string
  mail_id: number
  at: string
}

export type CardIssue = {
  no: string
  title: string
  status: 'open' | 'resolved' | 'deferred' | 'cancelled'
  judgment: string
  mail_id: number
  history: CardHistory[]
  items: CardIssueItem[]
  links: string[]
}

type EvidenceContext = {
  mail_id: number
  before: string
  quote: string
  after: string
}

type EvidenceEntry =
  | { status: 'loading' }
  | { status: 'error' }
  | { status: 'ready'; data: EvidenceContext }

const ISSUE_STATUS: Record<string, string> = {
  open: '미결',
  deferred: '보류',
  resolved: '해결',
  cancelled: '취소',
}

const ITEM_KIND: Record<string, string> = {
  decision: '결정',
  action: '할 일',
  open_point: '미결/향후',
  fact: '사실',
}

const DIRECTION_LABEL: Record<string, string> = {
  mine: '내가 할 일',
  waiting: '기다리는 일',
  others: '다른 사람끼리',
}

const ITEM_STATE: Record<string, string> = {
  done: '완료',
  resolved: '해결',
  cancelled: '취소',
  unknown: '모름',
  superseded: '대체됨',
}

function itemMeta(item: CardIssueItem): string[] {
  const parts: string[] = []
  if (item.kind === 'action') {
    if (item.owner) parts.push(`담당 ${item.owner}`)
    const paren = [DIRECTION_LABEL[item.direction], item.due ? `기한 ${item.due}` : ''].filter(Boolean)
    if (paren.length > 0) parts.push(`(${paren.join(', ')})`)
  }
  if (item.replaces) parts.push(`(${item.replaces} 대체)`)
  if (item.state === 'superseded') {
    parts.push(item.superseded_by ? `대체됨 · ${item.superseded_by}` : '대체됨')
  } else if (item.state && item.state !== 'open' && ITEM_STATE[item.state]) {
    parts.push(ITEM_STATE[item.state])
  }
  return parts
}

function EvidencePopup({ entry }: { entry: EvidenceEntry | undefined }) {
  if (!entry || entry.status === 'loading') {
    return <div role="tooltip" className="issue-evidence-popup">근거를 불러오는 중…</div>
  }
  if (entry.status === 'error') {
    return <div role="tooltip" className="issue-evidence-popup">근거를 불러올 수 없습니다.</div>
  }
  const { mail_id, before, quote, after } = entry.data
  const href = `/mail/${mail_id}#${new URLSearchParams({ find: quote })}`
  return (
    <div role="tooltip" className="issue-evidence-popup">
      <p className="issue-evidence-text">
        {before}
        <mark>{quote}</mark>
        {after}
      </p>
      <a className="issue-evidence-open" href={href} target="_blank" rel="noopener noreferrer">
        메일에서 보기
      </a>
    </div>
  )
}

export function IssueList({ threadId, issues }: { threadId: number; issues: CardIssue[] }) {
  const [cache, setCache] = useState<Record<string, EvidenceEntry>>({})
  const [hoveredRef, setHoveredRef] = useState<string | null>(null)
  const [pinnedRef, setPinnedRef] = useState<string | null>(null)
  const cacheRef = useRef<Map<string, EvidenceContext>>(new Map())
  const inflightRef = useRef<Map<string, Promise<EvidenceContext | null>>>(new Map())

  const ensureEvidence = useCallback(async (ref: string): Promise<EvidenceContext | null> => {
    const existing = cacheRef.current.get(ref)
    if (existing) return existing
    const pending = inflightRef.current.get(ref)
    if (pending) return pending
    setCache(prev => (prev[ref] ? prev : { ...prev, [ref]: { status: 'loading' } }))
    const promise = request<EvidenceContext>(`/cards/${threadId}/evidence/${encodeURIComponent(ref)}`)
      .then(data => {
        cacheRef.current.set(ref, data)
        setCache(prev => ({ ...prev, [ref]: { status: 'ready', data } }))
        return data
      })
      .catch(() => {
        setCache(prev => ({ ...prev, [ref]: { status: 'error' } }))
        return null
      })
      .finally(() => {
        inflightRef.current.delete(ref)
      })
    inflightRef.current.set(ref, promise)
    return promise
  }, [threadId])

  const openEvidenceMail = useCallback(async (ref: string, mailId: number) => {
    if (!mailId) return
    const cached = cacheRef.current.get(ref)
    if (cached) {
      const url = `/mail/${cached.mail_id}#${new URLSearchParams({ find: cached.quote })}`
      window.open(url, '_blank', 'noopener,noreferrer')
      return
    }
    const popup = window.open('', '_blank')
    if (popup) popup.opener = null
    const ctx = await ensureEvidence(ref)
    const url = ctx
      ? `/mail/${ctx.mail_id}#${new URLSearchParams({ find: ctx.quote })}`
      : `/mail/${mailId}`
    if (popup) popup.location.href = url
    else window.open(url, '_blank', 'noopener,noreferrer')
  }, [ensureEvidence])

  const showHover = (ref: string) => {
    setHoveredRef(ref)
    void ensureEvidence(ref)
  }

  const hideHover = (ref: string) => {
    setHoveredRef(cur => (cur === ref ? null : cur))
  }

  const togglePin = (ref: string) => {
    setPinnedRef(cur => {
      const next = cur === ref ? null : ref
      if (next) void ensureEvidence(next)
      return next
    })
  }

  const isVisible = (ref: string) => pinnedRef === ref || hoveredRef === ref

  const active = issues.filter(i => i.status === 'open' || i.status === 'deferred')
  const closed = issues.filter(i => i.status === 'resolved' || i.status === 'cancelled')

  if (issues.length === 0) {
    return (
      <section aria-label="이슈 목록">
        <h4>이슈</h4>
        <p className="muted">정리된 이슈가 없습니다.</p>
      </section>
    )
  }

  const renderIssue = (issue: CardIssue, defaultOpen: boolean) => (
    <details
      key={issue.no}
      className={`issue-card${defaultOpen ? '' : ' issue-card-closed'}`}
      open={defaultOpen}
      data-issue={issue.no}
      data-status={issue.status}
      onKeyDown={event => {
        if (event.key === 'Escape' && (pinnedRef || hoveredRef)) {
          event.stopPropagation()
          setPinnedRef(null)
          setHoveredRef(null)
        }
      }}
    >
      <summary className="issue-summary">
        <span className="issue-caret" aria-hidden="true">▸</span>
        <span className="issue-title">{issue.title}</span>
        <span className={`issue-status-badge issue-status-${issue.status}`}>
          {ISSUE_STATUS[issue.status] ?? issue.status} · AI 판단
        </span>
      </summary>
      <div className="issue-body">
        {issue.judgment && (
          <div
            className="issue-row issue-judgment-row"
            onMouseEnter={() => showHover(issue.no)}
            onMouseLeave={() => hideHover(issue.no)}
          >
            <button
              type="button"
              className="issue-row-main"
              onClick={() => void openEvidenceMail(issue.no, issue.mail_id)}
            >
              <span className="issue-judgment-text">{issue.judgment}</span>
            </button>
            <button
              type="button"
              className="issue-info-btn"
              aria-label={`${issue.title} 판단 근거 보기`}
              aria-expanded={isVisible(issue.no)}
              onClick={() => togglePin(issue.no)}
              onFocus={() => showHover(issue.no)}
              onBlur={() => hideHover(issue.no)}
            >
              ⓘ
            </button>
            {isVisible(issue.no) && <EvidencePopup entry={cache[issue.no]} />}
          </div>
        )}

        {issue.items.length > 0 && (
          <ul className="issue-items">
            {issue.items.map(item => {
              const meta = itemMeta(item)
              return (
                <li
                  key={item.no}
                  className={`issue-row${item.state === 'superseded' ? ' issue-item-superseded' : ''}`}
                  data-item={item.no}
                  onMouseEnter={() => showHover(item.no)}
                  onMouseLeave={() => hideHover(item.no)}
                >
                  <button
                    type="button"
                    className="issue-row-main"
                    onClick={() => void openEvidenceMail(item.no, item.mail_id)}
                  >
                    <span className="issue-kind-tag">{ITEM_KIND[item.kind] ?? item.kind}</span>
                    <span className="issue-item-text">{item.text}</span>
                    {meta.length > 0 && <span className="issue-item-meta">{meta.join(' ')}</span>}
                  </button>
                  <button
                    type="button"
                    className="issue-info-btn"
                    aria-label={`${item.no} 근거 보기`}
                    aria-expanded={isVisible(item.no)}
                    onClick={() => togglePin(item.no)}
                    onFocus={() => showHover(item.no)}
                    onBlur={() => hideHover(item.no)}
                  >
                    ⓘ
                  </button>
                  {isVisible(item.no) && <EvidencePopup entry={cache[item.no]} />}
                </li>
              )
            })}
          </ul>
        )}

        {issue.links.length > 0 && (
          <p className="issue-links">관련 이슈: {issue.links.join(', ')}</p>
        )}

        {issue.history.length > 0 && (
          <details className="issue-history">
            <summary>상태 이력 ({issue.history.length})</summary>
            <ul className="issue-history-list">
              {issue.history.map(h => {
                const ref = `${issue.no}h${h.seq}`
                return (
                  <li
                    key={ref}
                    className="issue-row"
                    onMouseEnter={() => showHover(ref)}
                    onMouseLeave={() => hideHover(ref)}
                  >
                    <button
                      type="button"
                      className="issue-row-main"
                      onClick={() => void openEvidenceMail(ref, h.mail_id)}
                    >
                      <MailDate date={h.at} /> · {ISSUE_STATUS[h.status] ?? h.status} ·{' '}
                      <span className="issue-item-text">{h.reason}</span>
                    </button>
                    <button
                      type="button"
                      className="issue-info-btn"
                      aria-label={`${issue.no} 이력 ${h.seq} 근거 보기`}
                      aria-expanded={isVisible(ref)}
                      onClick={() => togglePin(ref)}
                      onFocus={() => showHover(ref)}
                      onBlur={() => hideHover(ref)}
                    >
                      ⓘ
                    </button>
                    {isVisible(ref) && <EvidencePopup entry={cache[ref]} />}
                  </li>
                )
              })}
            </ul>
          </details>
        )}
      </div>
    </details>
  )

  return (
    <section aria-label="이슈 목록">
      <h4>이슈</h4>
      <div className="issue-list">
        {active.map(issue => renderIssue(issue, true))}
        {closed.map(issue => renderIssue(issue, false))}
      </div>
    </section>
  )
}
