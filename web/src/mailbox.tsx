import { useCallback, useEffect, useRef, useState } from 'react'
import { FilterChip } from './filter-chip.tsx'
import { MailOpen, Search, Sparkles, SlidersHorizontal } from 'lucide-react'
import { cachedRequest, request } from './http.ts'
import { MailViewer } from './viewer.tsx'
import { MailListContent } from './mail-list.tsx'
import { RECORD_ONLY_HINT } from './lib/labels.ts'
import { FieldHint } from './info.tsx'

type Person = { name: string | null; address: string | null }
type Line = {
  id: number; mail_id: number; thread_id: number | null; subject: string; time: string
  participants: Person[]; participant_count: number; mail_count: number; summary: string
  summary_fallback: boolean; has_attachments: boolean; restored: boolean; record_only: boolean
  not_indexed: boolean; interpretation_pending: boolean
}
type Page = { items: Line[]; next_cursor: string | null; has_mail: boolean; show_interpretation_pending: boolean }
type Facets = { folders: { id: number; path: string; mail_count: number }[]; people: Person[] }
const FILTERS = ['folder', 'from', 'to', 'sender', 'participant', 'recipient', 'state', 'has_attachment', 'q']
const LABELS: Record<string, string> = { from: '시작 날짜', to: '끝 날짜', sender: '보낸 사람', participant: '참여자', recipient: '내 수신', state: '등재 상태', has_attachment: '첨부 있음', q: '빠른 거르기' }
const selectedMail = () => Number(/^#mail\/(\d+)$/.exec(window.location.hash)?.[1]) || null

function writeURL(params: URLSearchParams, mid: number | null) {
  const query = params.toString()
  window.history.replaceState(null, '', `${window.location.pathname}${query ? `?${query}` : ''}#mail${mid ? `/${mid}` : ''}`)
}

export function MailboxView() {
  const [params, setParams] = useState(() => new URLSearchParams(window.location.search))
  const [selected, setSelected] = useState(selectedMail)
  const [result, setResult] = useState<Page | null>(null)
  const [facets, setFacets] = useState<Facets>({ folders: [], people: [] })
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [retry, setRetry] = useState(0)
  const [expanded, setExpanded] = useState<Record<number, Line[]>>({})
  const [expanding, setExpanding] = useState<number | null>(null)
  const list = useRef<HTMLDivElement>(null)
  const sentinel = useRef<HTMLDivElement>(null)
  const generation = useRef(0)
  const fetchingNext = useRef(false)
  const loadedQuery = useRef('')
  const view = params.get('view') === 'mail' ? 'mail' : 'thread'
  const query = params.toString()
  const personPrefix = params.get('participant') || params.get('sender') || ''
  const activeFilters = [...params.entries()].filter(([key]) => FILTERS.includes(key))

  useEffect(() => {
    if (!window.location.hash) writeURL(new URLSearchParams(window.location.search), null)
    const sync = () => { setParams(new URLSearchParams(window.location.search)); setSelected(selectedMail()) }
    window.addEventListener('hashchange', sync)
    window.addEventListener('popstate', sync)
    return () => { window.removeEventListener('hashchange', sync); window.removeEventListener('popstate', sync) }
  }, [])

  useEffect(() => {
    let live = true
    const id = ++generation.current
    fetchingNext.current = false
    const timer = window.setTimeout(() => {
      setBusy(true); setError(''); setResult(null); setExpanded({}); setExpanding(null)
      void request<Page>(`/mailbox?${query}`).then(value => {
        if (live && generation.current === id) { loadedQuery.current = query; setResult(value); list.current?.scrollTo(0, 0) }
      }).catch(e => { if (live) setError(String(e)) }).finally(() => { if (live) setBusy(false) })
    }, 180)
    return () => { live = false; window.clearTimeout(timer) }
  }, [query, retry])

  useEffect(() => {
    let live = true
    const timer = window.setTimeout(() => {
      void request<Facets>(`/mailbox/facets?q=${encodeURIComponent(personPrefix)}`)
        .then(value => { if (live) setFacets(value) }).catch(e => { if (live) setError(String(e)) })
    }, 180)
    return () => { live = false; window.clearTimeout(timer) }
  }, [personPrefix])

  const next = useCallback(async () => {
    if (!result?.next_cursor || busy || fetchingNext.current || loadedQuery.current !== query) return
    const id = generation.current
    fetchingNext.current = true; setBusy(true); setError('')
    try {
      const value = await request<Page>(`/mailbox?${query}&cursor=${encodeURIComponent(result.next_cursor)}`)
      if (id === generation.current) setResult(previous => previous ? { ...value, items: [...previous.items, ...value.items] } : value)
    } catch (e) { if (id === generation.current) setError(String(e)) }
    finally { if (id === generation.current) { fetchingNext.current = false; setBusy(false) } }
  }, [result, busy, query])

  useEffect(() => {
    const element = sentinel.current
    if (!element || !result?.next_cursor) return
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) void next()
    }, { root: list.current, rootMargin: '150px' })
    observer.observe(element)
    return () => observer.disconnect()
  }, [next, result?.next_cursor])

  const change = (key: string, values: string | string[]) => {
    const copy = new URLSearchParams(params)
    copy.delete(key)
    for (const value of Array.isArray(values) ? values : [values]) if (value) copy.append(key, value)
    copy.delete('cursor')
    setParams(copy); writeURL(copy, selected)
  }
  const open = (mid: number | null) => { setSelected(mid); writeURL(params, mid) }
  const clear = () => {
    const copy = new URLSearchParams({ view })
    setParams(copy); writeURL(copy, selected)
  }
  const period = (days: number) => {
    const now = new Date()
    const end = new Date(now.getFullYear(), now.getMonth(), now.getDate())
    const start = new Date(end); start.setDate(start.getDate() - days + 1)
    const iso = (date: Date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
    const copy = new URLSearchParams(params); copy.set('from', iso(start)); copy.set('to', iso(end))
    setParams(copy); writeURL(copy, selected)
  }
  const expand = async (thread: number) => {
    if (expanded[thread]) { setExpanded(previous => { const copy = { ...previous }; delete copy[thread]; return copy }); return }
    const id = generation.current
    setExpanding(thread)
    try {
      const value = await request<{ items: Line[] }>(`/mailbox/threads/${thread}`)
      if (id === generation.current) setExpanded(previous => ({ ...previous, [thread]: value.items }))
    } catch (e) { if (id === generation.current) setError(String(e)) }
    finally { if (id === generation.current) setExpanding(null) }
  }
  const choose = (mid: number) => { open(mid); list.current?.focus({ preventScroll: true }) }
  // 스레드 펼치기는 그 스레드 줄 안에 둔다(2026-11-26 e2e: 줄 아래 따로 떠 있어 어느 스레드 것인지 헷갈렸다).
  const rowText = (row: Line, top = false) => <MailListContent
    className="mailbox-row-top"
    sender={`${row.participants.map(p => p.name || p.address || '알 수 없음').join(', ')}${row.participant_count > 3 ? ` 외 ${row.participant_count - 3}` : ''}`}
    senderTitle={row.participants.map(p => [p.name, p.address].filter(Boolean).join(' · ')).join(', ')}
    subject={row.subject} date={row.time} preview={row.summary} fallback={row.summary_fallback}
    hasAttachments={row.has_attachments}
    details={<>{top && view === 'thread' && row.thread_id && row.mail_count > 1 && <button type="button" className="mailbox-expand" disabled={expanding === row.thread_id} aria-expanded={!!expanded[row.thread_id]} onClick={e => { e.stopPropagation(); void expand(row.thread_id!) }}>{expanded[row.thread_id] ? '스레드 접기' : `스레드 펼치기 · ${row.mail_count}통`}</button>}{row.record_only && <span title={RECORD_ONLY_HINT}>기록 전용</span>}{row.restored && <span>인용에서 복원</span>}{row.not_indexed && <span className="search-badge">색인 전</span>}{result?.show_interpretation_pending && row.interpretation_pending && <span className="search-badge">AI 정리 대기</span>}</>}
  />

  return <section className={`mailbox-layout${selected ? ' reading' : ''}`}>
    <section className="mailbox-left" aria-label="메일함 탐색">
      <div className="mailbox-toolbar">
        <label className="quick-search"><Search size={18} /><input aria-label="빠른 거르기" maxLength={200} value={params.get('q') ?? ''} onChange={e => change('q', e.target.value)} placeholder="제목·보낸 사람" /></label>
        <div className="actions"><label>보기 단위<select value={view} onChange={e => change('view', e.target.value)}><option value="thread">스레드</option><option value="mail">메일</option></select></label><a href={`?q=${encodeURIComponent(params.get('q') ?? '')}#search`}>검색 탭에서 찾기</a></div>
        <div className="filter-chips" aria-label="메일함 필터">{activeFilters.map(([key, value]) => {
          const title = key === 'folder' ? `폴더 ${facets.folders.find(f => String(f.id) === value)?.path ?? value}`
            : key === 'recipient' ? value === 'to_me' ? '나에게 직접 온 메일' : '참조로 받은 메일'
              : key === 'state' ? value === 'record_only' ? '기록 전용' : '등재' : key === 'has_attachment' ? '첨부 있음' : `${LABELS[key]} ${value}`
          return <FilterChip key={`${key}/${value}`} label={title} onRemove={() => change(key, params.getAll(key).filter(v => v !== value))}>{title}</FilterChip>
        })}</div>
        <div className="actions mailbox-quick"><button aria-pressed={params.get('recipient') === 'to_me'} onClick={() => change('recipient', params.get('recipient') === 'to_me' ? '' : 'to_me')}>나에게 직접 온 메일</button><button aria-pressed={params.get('recipient') === 'cc_me'} onClick={() => change('recipient', params.get('recipient') === 'cc_me' ? '' : 'cc_me')}>참조로 받은 메일</button></div>
        <details className="mailbox-filters"><summary><SlidersHorizontal size={15} />폴더·기간·사람·상태 필터</summary>
          <label>Outlook 폴더(여러 개 선택)<select multiple value={params.getAll('folder')} onChange={e => change('folder', [...e.target.selectedOptions].map(o => o.value))}>{facets.folders.map(f => <option key={f.id} value={f.id}>{f.path} · {f.mail_count}통</option>)}</select></label>
          <div className="actions"><button onClick={() => period(1)}>오늘</button><button onClick={() => period(7)}>7일</button><button onClick={() => period(30)}>30일</button></div>
          <div className="filter-dates"><label>시작 날짜<input type="date" value={params.get('from') ?? ''} onChange={e => change('from', e.target.value)} /></label><label>끝 날짜<input type="date" value={params.get('to') ?? ''} onChange={e => change('to', e.target.value)} /></label></div>
          <label>보낸 사람<input list="mailbox-people" maxLength={200} value={params.get('sender') ?? ''} onChange={e => change('sender', e.target.value)} /></label>
          <label>참여자<input list="mailbox-people" maxLength={200} value={params.get('participant') ?? ''} onChange={e => change('participant', e.target.value)} /></label>
          <datalist id="mailbox-people">{facets.people.map((p, i) => <option key={i} value={p.address || p.name || ''}>{p.name}</option>)}</datalist>
          <label>등재 상태<select value={params.get('state') ?? ''} onChange={e => change('state', e.target.value)}><option value="">전체</option><option value="indexed">등재</option><option value="record_only">기록 전용</option></select></label>
          <label><input type="checkbox" checked={params.get('has_attachment') === 'true'} onChange={e => change('has_attachment', e.target.checked ? 'true' : '')} />첨부 있음</label>
        </details>
      </div>
      {error && <p className="error" role="alert">{error} <button onClick={() => setRetry(value => value + 1)}>다시 시도</button></p>}
      {busy && <p role="status">메일함을 불러오고 있습니다.</p>}
      {result && !result.items.length && <p role="status">{result.has_mail ? <>조건에 맞는 메일 없음 · <button onClick={clear}>필터 지우기</button></> : <>아직 등재된 메일이 없습니다 · <a href="#sources">진행 상황 보기(가져오기)</a></>}</p>}
      <div ref={list} className="mailbox-list" role="listbox" aria-label="메일함 목록" tabIndex={0} aria-busy={busy}
        onKeyDown={e => {
          if (e.target !== e.currentTarget || !result?.items.length) return
          const rows = result.items.flatMap(row => [row, ...(expanded[row.thread_id ?? 0] ?? []).filter(child => child.mail_id !== row.mail_id)])
          const index = rows.findIndex(row => row.mail_id === selected)
          if (e.key === 'Enter' && selected) { e.preventDefault(); window.open(`/mail/${selected}`, '_blank', 'noopener,noreferrer'); return }
          if (!['ArrowDown', 'ArrowUp'].includes(e.key)) return
          e.preventDefault()
          const nextIndex = index < 0 ? e.key === 'ArrowDown' ? 0 : rows.length - 1 : Math.max(0, Math.min(rows.length - 1, index + (e.key === 'ArrowDown' ? 1 : -1)))
          const mid = rows[nextIndex].mail_id
          open(mid); list.current?.querySelector(`[data-mail-id="${mid}"]`)?.scrollIntoView({ block: 'nearest' })
        }}>
        {result?.items.map(row => <div className="mailbox-group" key={row.id}>
          <div role="option" aria-selected={row.mail_id === selected} data-mail-id={row.mail_id} className={`mailbox-row${row.record_only ? ' record-only' : ''}`} onClick={() => choose(row.mail_id)}>{rowText(row, true)}</div>
          {view === 'thread' && expanded[row.thread_id ?? 0]?.map(child => <div role="option" aria-selected={child.mail_id === selected} data-mail-id={child.mail_id} key={child.id} className={`mailbox-row mailbox-child${child.record_only ? ' record-only' : ''}`} onClick={() => choose(child.mail_id)}>{rowText(child)}</div>)}
        </div>)}
        <div ref={sentinel} className="mailbox-sentinel" />
        {result?.next_cursor && <button disabled={busy} onClick={() => void next()}>50통 더 보기</button>}
      </div>
    </section>
    <section className="mailbox-reading" aria-label="메일 읽기 창">{selected ? <MailViewer mailId={selected} embedded onSelect={open} onBack={() => open(null)} /> :
      <div className="mail-welcome">
        <div className="letter-art" aria-hidden="true"><MailOpen size={46} strokeWidth={1.5} /><Sparkles size={26} /></div>
        <h3>읽을 메일을 선택하세요</h3>
        <p>목록에서 메일을 선택하면 여기에서 읽을 수 있습니다.</p>
        <a href="#ask"><Sparkles size={16} />메일에 대해 질문하기</a>
      </div>}
    </section>
  </section>
}

export function MailboxSettings() {
  const [enabled, setEnabled] = useState<boolean | null>(null)
  const [saved, setSaved] = useState('')
  const [blockImages, setBlockImages] = useState<boolean | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    let live = true
    void cachedRequest<{ show_interpretation_pending: boolean }>('/settings/mailbox').then(value => { if (live) setEnabled(value.show_interpretation_pending) }).catch(e => { if (live) setError(String(e)) })
    void request<{ block_external_images: boolean }>('/settings/viewer').then(value => { if (live) setBlockImages(value.block_external_images) }).catch(e => { if (live) setError(String(e)) })
    return () => { live = false }
  }, [])
  const save = async (checked: boolean) => {
    setBusy(true); setError(''); setSaved('')
    try { await request('/settings/mailbox', { show_interpretation_pending: checked }); setEnabled(checked); setSaved('배지 표시 설정을 저장했습니다.') }
    catch (e) { setError(String(e)) }
    finally { setBusy(false) }
  }
  const saveImages = async (checked: boolean) => {
    const previous = blockImages
    setBlockImages(checked)
    setBusy(true); setError(''); setSaved('')
    try { await request('/settings/viewer', { block_external_images: checked }); setSaved('이미지 표시 설정을 저장했습니다.') }
    catch (e) { setBlockImages(previous); setError(String(e)) }
    finally { setBusy(false) }
  }
  return <section className="card checkbox-stack mailbox-options"><h3>메일함 표시</h3><label><input type="checkbox" checked={enabled ?? false} disabled={enabled === null || busy} onChange={e => void save(e.target.checked)} />AI 정리 대기 배지 표시</label><label><input type="checkbox" checked={blockImages ?? false} disabled={blockImages === null || busy} onChange={e => void saveImages(e.target.checked)} />외부 이미지 차단<FieldHint className="hint">기본으로 https 이미지를 표시합니다. 차단하면 메일마다 표시를 눌러 불러옵니다.</FieldHint></label>{(busy || saved) && <p role="status">{busy ? '저장 중…' : saved}</p>}{error && <p role="alert" className="error">{error}</p>}</section>
}
