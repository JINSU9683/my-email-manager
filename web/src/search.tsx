import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react'
import { request } from './http.ts'
import { FilterChip } from './filter-chip.tsx'
import { MailListContent } from './mail-list.tsx'
import { RECORD_ONLY_HINT } from './lib/labels.ts'

type Filters = { from?: string | null; to?: string | null; people?: string[] }
type Rewrite = { query: string; variants: string[]; filters: Filters }
type Hit = {
  mail_id: number; thread_id: number | null; subject: string; sender_name: string | null
  carrier_mail_id?: number | null; restored?: boolean
  sender_address: string | null; date: string | null; record_only: boolean
  preview: { text: string; highlights: [number, number][] }
  attachments: string[]; location: { id?: number; stale?: boolean } | null
  thread_matches?: Hit[]; more_in_thread?: number
  score?: number; keyword_rank?: number | null; semantic_rank?: number | null; exact_identifier_rank?: number
}
type Result = {
  items: Hit[]; page: number; has_more: boolean; total: number; rewrite: Rewrite; filters: Filters
  people: { text: string; found: boolean; addresses: string[] }[]
  skipped: Record<string, string>; timings: Record<string, number>
}

const STAGES: Record<string, string> = {
  rewrite: '질의 변환', keyword: '키워드', vector: '의미 검색', fusion: '결합',
  expansion: '확장', reranker: '리랭커', presentation: '결과 정리', total: '전체',
}

const SORTS = { combined: '종합', keyword: '키워드 일치', semantic: '의미 유사도', newest: '최신순', oldest: '오래된순' } as const
type Sort = keyof typeof SORTS
function sorted(items: Hit[], sort: Sort): Hit[] {
  const compare = (a: Hit, b: Hit) => {
    if (sort === 'keyword' || sort === 'semantic') {
      const field = sort === 'keyword' ? 'keyword_rank' : 'semantic_rank'
      return (a[field] ?? Infinity) - (b[field] ?? Infinity) || (b.score ?? 0) - (a.score ?? 0) || a.mail_id - b.mail_id
    }
    if (sort === 'newest' || sort === 'oldest') {
      if (!a.date || !b.date) return a.date ? -1 : b.date ? 1 : a.mail_id - b.mail_id
      const order = new Date(a.date).getTime() - new Date(b.date).getTime()
      return (sort === 'newest' ? -order : order) || a.mail_id - b.mail_id
    }
    return (a.exact_identifier_rank ?? Infinity) - (b.exact_identifier_rank ?? Infinity)
      || (b.score ?? 0) - (a.score ?? 0) || a.mail_id - b.mail_id
  }
  // 정렬 기준에 맞는 메일을 스레드 대표로 삼아 접힌 결과도 같은 기준을 따른다.
  return items.map(hit => {
    const members = [hit, ...(hit.thread_matches ?? [])].sort(compare)
    return { ...members[0], thread_matches: members.slice(1), more_in_thread: members.length - 1 }
  }).sort(compare)
}

function Highlight({ text, ranges }: { text: string; ranges: [number, number][] }) {
  // 서버의 위치는 Python 유니코드 문자 기준이다. 이모지도 한 글자로 계산한다.
  const chars = Array.from(text)
  const nodes: ReactNode[] = []
  let cursor = 0
  for (const [start, end] of [...ranges].sort((a, b) => a[0] - b[0])) {
    if (start < cursor || end <= start || end > chars.length) continue
    nodes.push(chars.slice(cursor, start).join(''))
    nodes.push(<mark key={`${start}-${end}`}>{chars.slice(start, end).join('')}</mark>)
    cursor = end
  }
  nodes.push(chars.slice(cursor).join(''))
  return <>{nodes}</>
}

function MailResult({ hit }: { hit: Hit }) {
  const mail = hit.carrier_mail_id ?? hit.mail_id
  const chunk = hit.carrier_mail_id == null ? hit.location?.id : undefined
  return <div className="search-hit">
    <a className="search-hit-link" href={`/mail/${mail}${chunk ? `?chunk=${chunk}` : ''}`}>
      <MailListContent sender={hit.sender_name || hit.sender_address || '(보낸 사람 없음)'}
        senderTitle={[hit.sender_name, hit.sender_address].filter(Boolean).join(' · ')}
        subject={hit.subject} date={hit.date} hasAttachments={hit.attachments.length > 0}
        preview={<Highlight text={hit.preview.text} ranges={hit.preview.highlights} />} previewTitle={hit.preview.text}
        details={<>
          {hit.restored && <span>인용에서 복원{hit.carrier_mail_id != null && ` · 실어 온 메일 #${hit.carrier_mail_id}`}</span>}
          {hit.record_only && <span className="search-badge" title={RECORD_ONLY_HINT}>기록 전용</span>}
          {hit.attachments.length > 0 && <span>맞은 첨부 · {hit.attachments.join(' · ')}</span>}
          {hit.location?.stale && <span className="hint">다시 색인 필요</span>}
        </>}
      />
    </a>
  </div>
}

export function SearchView() {
  const [sort, setSort] = useState<Sort>(() => {
    const value = new URLSearchParams(window.location.search).get('sort')
    return value && value in SORTS ? value as Sort : 'combined'
  })
  const [question, setQuestion] = useState(new URLSearchParams(window.location.search).get('q') ?? '')
  const [submitted, setSubmitted] = useState('')
  const [result, setResult] = useState<Result | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [expanded, setExpanded] = useState<number[]>([])
  const [filterOpen, setFilterOpen] = useState(false)
  const [from, setFrom] = useState('')
  const [to, setTo] = useState('')
  const [person, setPerson] = useState('')
  const [editing, setEditing] = useState<number | null>(null)
  const [attachments, setAttachments] = useState(true)
  const [enriching, setEnriching] = useState(false)
  const [added, setAdded] = useState<number | null>(null)
  const sequence = useRef(0)
  const controller = useRef<AbortController | null>(null)
  useEffect(() => () => { sequence.current++; controller.current?.abort() }, [])
  const stop = () => {
    sequence.current++; controller.current?.abort(); controller.current = null
    setBusy(false); setEnriching(false); setAdded(null)
  }

  const search = async (filters?: Filters, page = 1, reuse = true, inFiles = attachments) => {
    const text = reuse && result ? submitted : question.trim()
    if (!text) return
    const current = ++sequence.current
    controller.current?.abort()
    const pending = new AbortController()
    controller.current = pending
    const url = new URL(window.location.href)
    url.searchParams.set('q', text); url.searchParams.set('sort', sort)
    window.history.replaceState(null, '', url)
    setBusy(true); setError(''); setEnriching(false); setAdded(null)
    if (!reuse && page === 1) setResult(null)
    try {
      const payload = {
        question: text, page, attachments: inFiles, ...(filters !== undefined ? { filters } : {}),
        ...(reuse && result ? { previous_rewrite: result.rewrite } : {}),
      }
      const next = await request<Result>('/search', payload, pending.signal)
      if (current !== sequence.current) return
      setResult(page > 1 && result ? { ...next, items: [...result.items, ...next.items] } : next)
      setSubmitted(text); setFrom(next.filters.from ?? ''); setTo(next.filters.to ?? '')
      setPerson(''); setEditing(null)
      if (page === 1) setExpanded([])
      setBusy(false)
      if (!reuse || !result) {
        setEnriching(true)
        try {
          const extra = await request<Result>('/search/enrich', payload, pending.signal)
          if (current !== sequence.current) return
          const before = new Set(next.items.flatMap(hit => [hit.mail_id, ...(hit.thread_matches ?? []).map(child => child.mail_id)]))
          const additions = extra.items.flatMap(hit => [hit.mail_id, ...(hit.thread_matches ?? []).map(child => child.mail_id)]).filter(id => !before.has(id))
          // 자동 필터가 생기면 그 범위로 교체해 칩과 결과가 일치하게 한다.
          const filtersChanged = JSON.stringify(next.filters) !== JSON.stringify(extra.filters)
          // 정확 일치 보존 순위는 보강 결과를 기준으로 한다.
          const initial = filtersChanged ? [] : next.items.map(hit => ({
            ...hit, exact_identifier_rank: undefined,
            thread_matches: hit.thread_matches?.map(child => ({ ...child, exact_identifier_rank: undefined })),
          }))
          const groups = new Map<string, Hit>()
          for (const hit of [...initial, ...extra.items]) {
            const key = hit.thread_id === null ? `mail:${hit.mail_id}` : `thread:${hit.thread_id}`
            const previous = groups.get(key)
            if (!previous) groups.set(key, hit)
            else {
              const members = new Map([previous, ...(previous.thread_matches ?? []), hit, ...(hit.thread_matches ?? [])].map(member => [member.mail_id, member]))
              const representative = members.get(hit.mail_id) ?? hit
              members.delete(hit.mail_id)
              groups.set(key, { ...representative, thread_matches: [...members.values()], more_in_thread: members.size })
            }
          }
          setResult({ ...extra, items: [...groups.values()], total: Math.max(extra.total, groups.size) })
          setFrom(extra.filters.from ?? ''); setTo(extra.filters.to ?? '')
          setAdded(new Set(additions).size)
        } catch (e) {
          if (current === sequence.current && !pending.signal.aborted) setError(e instanceof Error ? e.message : '검색 보강을 완료하지 못했습니다.')
        }
      }
    } catch (e) { if (current === sequence.current && !pending.signal.aborted) setError(e instanceof Error ? e.message : '검색하지 못했습니다.') }
    finally { if (current === sequence.current) { setBusy(false); setEnriching(false) } }
  }
  const change = (filters: Filters) => { void search(filters) }
  const apply = () => {
    if (from && to && from > to) { setError('시작 날짜는 끝 날짜보다 늦을 수 없습니다.'); return }
    const people = [...(result?.filters.people ?? [])]
    if (person.trim()) {
      if (editing !== null) people[editing] = person.trim()
      else people.push(person.trim())
    }
    void search({ from: from || null, to: to || null, people: [...new Set(people)] })
  }

  return <section aria-busy={busy}>
    <form className="search-box actions" onSubmit={(e) => { e.preventDefault(); void search(undefined, 1, false) }}>
      <label className="search-question">찾을 메일<input value={question} maxLength={2000} onChange={(e) => setQuestion(e.target.value)} placeholder="예: 지난달 박지훈님이 보낸 예산 검토 메일" /></label>
      <label className="search-option"><input type="checkbox" checked={attachments} disabled={busy} onChange={(e) => {
        const value = e.target.checked
        setAttachments(value)
        // 검색 뒤에 바꾸면 지난 질의 변환과 필터로 다시 계산한다(LLM 다시 안 부름).
        if (result) void search(result.filters, 1, true, value)
      }} />첨부 안에서도 찾기</label>
      <button disabled={!question.trim()}>검색</button>
      {(busy || enriching) && <button type="button" onClick={stop}>중지</button>}
    </form>
    {result && <div className="filter-chips" aria-label="검색 필터">
      {(result.filters.from || result.filters.to) && <FilterChip label="기간" disabled={busy}
        onEdit={() => { setFilterOpen(true); setEditing(null); setPerson('') }}
        onRemove={() => change({ ...result.filters, from: null, to: null })}>기간 {result.filters.from || '처음'} ~ {result.filters.to || '제한 없음'} 고치기</FilterChip>}
      {(result.filters.people ?? []).map((name, index) => <FilterChip key={name} label={name} disabled={busy}
        onEdit={() => { setPerson(name); setEditing(index); setFilterOpen(true) }}
        onRemove={() => change({ ...result.filters, people: result.filters.people?.filter((_, i) => i !== index) })}>
        {name}{result.people.find((p) => p.text === name)?.found === false ? ' · 찾지 못함(필터 제외)' : ''} 고치기
      </FilterChip>)}
    </div>}
    <details className="card setup-form" open={filterOpen} onToggle={(e) => setFilterOpen(e.currentTarget.open)}>
      <summary>기간·사람 필터 직접 더하기 / 고치기</summary>
      <form onSubmit={(e) => { e.preventDefault(); apply() }}>
        <fieldset disabled={busy}><legend>검색 필터</legend>
          <div className="filter-dates"><label>시작 날짜<input type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
            <label>끝 날짜<input type="date" value={to} onChange={(e) => setTo(e.target.value)} /></label></div>
          <label>{editing !== null ? '사람 고치기' : '사람 추가'}<input value={person} maxLength={200} onChange={(e) => setPerson(e.target.value)} placeholder="이름 또는 이메일 주소" /></label>
          <div className="actions"><button disabled={!question.trim() && !submitted}>필터 적용</button>
            {editing !== null && <button type="button" onClick={() => { setPerson(''); setEditing(null) }}>사람 고치기 취소</button>}</div>
        </fieldset>
      </form>
    </details>
    {busy && <p role="status">검색 중…</p>}
    {enriching && <p className="muted" role="status">검색 결과 보강 중…</p>}
    {!!added && <p role="status">보강된 결과 {added}건 추가</p>}
    {error && <p className="error" role="alert">{error}</p>}
    {result && <>
      <label className="search-sort">결과 정렬<select value={sort} onChange={e => {
        const value = e.target.value as Sort
        setSort(value)
        const url = new URL(window.location.href)
        url.searchParams.set('sort', value)
        window.history.replaceState(null, '', url)
      }}>{Object.entries(SORTS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
      <p className="muted">검색어 · {result.rewrite.query} · {result.total}개 결과(스레드별)</p>
      {Object.entries(result.skipped).map(([stage, reason]) => <p className="hint" role={stage === 'vector' ? 'status' : undefined} key={stage}>{reason}</p>)}
      {!result.items.length && !busy && <p role="status">맞는 메일이 없습니다. 검색어를 바꾸거나 기간·사람 필터를 줄여 보세요.</p>}
      <div className="mail-list search-results">{sorted(result.items, sort).map((hit) => <article className="search-group" key={hit.mail_id}>
        <MailResult hit={hit} />
        {!!hit.more_in_thread && <div className="actions"><button aria-expanded={expanded.includes(hit.mail_id)} disabled={busy} onClick={() => setExpanded(expanded.includes(hit.mail_id) ? expanded.filter((id) => id !== hit.mail_id) : [...expanded, hit.mail_id])}>
          {expanded.includes(hit.mail_id) ? '스레드 접기' : `이 스레드에서 ${hit.more_in_thread}통 더`}
        </button></div>}
        {expanded.includes(hit.mail_id) && <div className="thread-matches">{hit.thread_matches?.map((child) => <Fragment key={child.mail_id}><MailResult hit={child} /></Fragment>)}</div>}
      </article>)}</div>
      {result.has_more && <div className="actions"><button disabled={busy} onClick={() => void search(result.filters, result.page + 1)}>더 보기</button></div>}
      {/* 단계별 시간은 문제를 볼 때만 펼친다(2026-11-26 e2e: 결과 아래에 늘 보였다). */}
      <details className="search-timings muted"><summary>검색 {(result.timings.total ?? 0).toFixed(1)}초</summary><p aria-label="단계별 검색 시간">{Object.entries(result.timings).map(([key, seconds]) => `${STAGES[key] ?? key} ${seconds.toFixed(2)}초`).join(' · ')}</p></details>
    </>}
    {!result && !busy && <p className="muted">메일 본문과 첨부에서 찾습니다. 질문에 있는 기간과 사람은 검색 후 필터로 확인할 수 있습니다.</p>}
  </section>
}
