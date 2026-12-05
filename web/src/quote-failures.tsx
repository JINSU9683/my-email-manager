import { useEffect, useState } from 'react'
import { request } from './http.ts'

type Person = { name: string | null; address: string | null }
type Header = { sender_name: string | null; sender_address: string | null; sent_local: string | null; to: Person[]; cc: Person[]; subject: string | null; raw: string }
type Missing = 'sender' | 'sent' | 'to'
type Failure = { mail_id: number; seq: number; subject: string | null; sender_name: string | null; sender_address: string | null; sent_at: string | null; missing: Missing[]; absent: Missing[]; header_raw: string; parsed: Header; preview: string }
type Copy = { source: string | null; folder: string | null; status: string }
type Excerpt = { kind: 'html' | 'text'; how: 'marker' | 'anchor' | 'range_start'; point: number; length: number; before: string; after: string }
type Source = { parsed_header: Header; raw_quote_text: string | null; raw_quote_html: string | null; source_html: string | null; source_excerpt: Excerpt | null; source_error?: string }
type Detail = Failure & Source & { parent_copies: Copy[] }
type Restored = { id: number; subject: string | null; sender_name: string | null; sender_address: string | null; sent_at: string | null; parent_count: number }
type RestoredDetail = { mail_id: number; subject: string | null; parents: (Source & { parent_id: number; stored_header: Header; parent_subject: string | null; parent_sender_name: string | null; parent_sender_address: string | null; parent_sent_at: string | null; parent_copies: Copy[] })[] }
type Page = { items: Failure[]; counts: Record<'total' | Missing, number> & { absent_in_source?: number }; mail_counts: Record<'total' | Missing, number>; next_cursor: string | null }
type ReparseState = 'queued' | 'running' | 'paused' | 'done' | 'failed' | 'cancelled'
type Reparse = { id: number; state: ReparseState; done: number; total: number; result: Record<'parsed' | 'fixed' | 'still' | 'errors', number> }
const ACTIVE: ReparseState[] = ['queued', 'running', 'paused']
type RestoredPage = { items: Restored[]; next_cursor: string | null }
const LABEL: Record<Missing, string> = { sender: '보낸 사람 없음', sent: '보낸 시각 없음', to: '받는 사람 없음' }
const ABSENT: Record<Missing, string> = { sender: '보낸 사람', sent: '보낸 시각', to: '받는 사람' }
const person = (p: Person) => [p.name, p.address].filter(Boolean).join(' ')
const value = (v: string | null | undefined) => v || '못 읽음'
// 다시 파싱 빌드의 진행·결과 한 줄(수집 설계 "인용 진단에서 다시 파싱").
function reparseLine(job: Reparse) {
  const count = `${job.done}/${job.total}통`
  if (job.state === 'queued') return `다시 파싱 대기 중 · ${count} · 앞선 가져오기가 끝나면 시작합니다`
  if (job.state === 'running') return `다시 파싱 중 · ${count}`
  if (job.state === 'paused') return `다시 파싱 일시정지 · ${count} · 상단 상태 배지에서 재개하세요`
  if (job.state === 'failed') return '다시 파싱을 끝내지 못했습니다. 상단 상태 배지에서 다시 시도하세요.'
  if (job.state === 'cancelled') return `다시 파싱을 취소했습니다 · ${count}`
  const r = job.result
  return `다시 파싱 ${r.parsed}통 · 복원 또는 연결 ${r.fixed}통 · 여전히 실패 ${r.still}통 · 오류 ${r.errors}통`
}
const COPY_STATES: Record<string, string> = { removed_from_mailbox: '메일함에서 사라짐', outside_offline_window: '오프라인 기간 밖', source_unregistered: '가져올 곳 등록 해제' }
const locations = (copies: Copy[]) => copies.length ? copies.map(c => `${c.source ?? '가져올 곳 없음'} / ${c.folder ?? '폴더 없음'}${COPY_STATES[c.status] ? ` (${COPY_STATES[c.status]})` : ''}`).join(', ') : 'Outlook 위치 기록 없음'

const HOW: Record<Excerpt['how'], string> = { marker: '인용 표시 요소 시작', anchor: '머리글·본문 낱말을 원문에서 찾은 자리', range_start: '낱말을 찾지 못해 범위 시작' }

// 진단 파일은 누를 때만 화면에서 만든다. 열어도 HTML이 실행되지 않게 글자 파일로 저장한다(수집 설계 "실패 부분 받기").
function saveText(name: string, text: string) {
  const url = URL.createObjectURL(new Blob([String.fromCharCode(0xfeff), text], { type: 'text/plain;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = name
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function failureReport(d: Detail) {
  const e = d.source_excerpt
  const lines = [
    '메일 매니저 파싱 실패 진단 파일',
    `메일 번호: ${d.mail_id} · 인용 순번: ${d.seq}`,
    `제목: ${d.subject ?? '제목 없음'}`,
    `빠진 항목: ${d.missing.map(key => LABEL[key]).join(', ') || '없음'}`,
    '', '===== 저장된 머리글 원문 =====', d.header_raw || '(머리글 없음)', '',
  ]
  if (e) lines.push(
    `원문 종류: ${e.kind === 'html' ? 'HTML' : '추출한 글'} · 실패 지점: ${e.point}/${e.length}자 · 찾은 방법: ${HOW[e.how]}`,
    `===== 실패 지점 앞 ${e.before.length}자 =====`, e.before,
    `===== 실패 지점부터 ${e.after.length}자 =====`, e.after,
  )
  else lines.push(`원문 발췌 없음${d.source_error ? ` (${d.source_error})` : ''}`)
  lines.push('', '===== 정규화한 인용 본문 =====', d.raw_quote_text ?? '(원본 인용을 읽지 못함)')
  return lines.join('\n')
}

// 인용을 담은 원래 메일: Outlook에서 원천을 찾을 수 있게 위치까지 보인다.
function Origin({ id, subject, sender, sent, copies }: { id: number; subject: string | null; sender: string; sent: string | null; copies: Copy[] }) {
  return <section className="quote-origin" aria-label="인용을 담은 메일"><h4>인용을 담은 메일</h4><table><tbody>
    <tr><th>제목</th><td><a href={`/mail/${id}`} target="_blank" rel="noreferrer">{subject || '제목 없음'}</a></td></tr>
    <tr><th>보낸 사람</th><td>{sender || '알 수 없음'}</td></tr>
    <tr><th>보낸 시각</th><td>{sent ? new Date(sent).toLocaleString('ko-KR') : '알 수 없음'}</td></tr>
    <tr><th>Outlook 위치</th><td>{locations(copies)}</td></tr>
  </tbody></table></section>
}

function Parsed({ header }: { header: Header }) {
  return <table><tbody>{[
    ['보낸 사람', person({ name: header.sender_name, address: header.sender_address })],
    ['보낸 시각', header.sent_local], ['받는 사람', header.to.map(person).join('; ')],
    ['참조', header.cc.map(person).join('; ')], ['제목', header.subject],
  ].map(([label, text]) => <tr key={label}><th>{label}</th><td>{value(text)}</td></tr>)}</tbody></table>
}

function SourceView({ source }: { source: Source }) {
  return <>{source.source_error && <p role="alert" className="error">원본을 읽지 못했습니다: {source.source_error}</p>}
    <h4>원본 다시 읽은 결과</h4><Parsed header={source.parsed_header} />
    <h4>인용 본문</h4><pre>{source.raw_quote_text ?? '원본 인용을 읽지 못했습니다.'}</pre>
    <details><summary>인용 HTML</summary><pre>{source.raw_quote_html ?? 'HTML 없음'}</pre></details>
    <details><summary>원본 메일 HTML</summary><pre>{source.source_html ?? 'HTML 없음'}</pre></details>
  </>
}

// 제목 줄부터 다음 머리글 항목 전까지의 원문을 보존하여 이어진 제목도 비교한다.
function subjectLines(raw: string) {
  const lines = raw.split('\n')
  const start = lines.findIndex(line => /^\s*\**\s*(제목|Subject)\s*\**\s*:/i.test(line))
  if (start < 0) return '못 읽음'
  const tail = lines.slice(start + 1)
  const end = tail.findIndex(line => !line.trim() || /^\s*\**\s*(From|Sent|Date|To|Cc|보낸\s*사람|보낸\s*날짜|받는\s*사람|참조)\s*\**\s*:/i.test(line))
  return [lines[start], ...tail.slice(0, end < 0 ? undefined : end)].join('\n')
}

export function QuoteFailuresView() {
  const [mode, setMode] = useState<'failed' | 'restored'>('failed')
  const [filter, setFilter] = useState<Missing | ''>('')
  const [page, setPage] = useState<Page | null>(null)
  const [restored, setRestored] = useState<RestoredPage | null>(null)
  const [detail, setDetail] = useState<Detail | null>(null)
  const [restoredDetail, setRestoredDetail] = useState<RestoredDetail | null>(null)
  const [selected, setSelected] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [reload, setReload] = useState(0)
  const [job, setJob] = useState<Reparse | null>(null)
  const [starting, setStarting] = useState(false)
  const [watch, setWatch] = useState(0)
  const reparsing = starting || (job !== null && ACTIVE.includes(job.state))
  useEffect(() => {
    const controller = new AbortController()
    const url = mode === 'failed' ? `/quote-failures?missing=${filter}`.replace(/\?missing=$/, '') : '/quote-failures/restored'
    void request<Page | RestoredPage>(url, undefined, controller.signal).then(result => {
      if (mode === 'failed') setPage(result as Page); else setRestored(result as RestoredPage)
    }).catch(e => { if (!controller.signal.aborted) setError(String(e)) }).finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [mode, filter, reload])
  useEffect(() => {
    if (!selected) return
    const controller = new AbortController()
    const url = mode === 'failed' ? `/quote-failures/${selected}` : `/quote-failures/restored/${selected}`
    void request<Detail | RestoredDetail>(url, undefined, controller.signal).then(result => {
      if (mode === 'failed') setDetail(result as Detail); else setRestoredDetail(result as RestoredDetail)
    }).catch(e => { if (!controller.signal.aborted) setError(String(e)) })
    return () => controller.abort()
  }, [mode, selected])
  // 다시 파싱 진행을 따라가다 끝나면 목록을 새로 읽는다. 일시정지 중에는 느리게 확인한다.
  useEffect(() => {
    let stopped = false
    let timer: number | undefined
    let previous: ReparseState | undefined
    const poll = async () => {
      try {
        const { build } = await request<{ build: Reparse | null }>('/quote-failures/reparse')
        if (stopped) return
        setJob(build)
        if (build && previous && ACTIVE.includes(previous) && !ACTIVE.includes(build.state)) {
          setSelected(''); setDetail(null); setRestoredDetail(null); setPage(null); setRestored(null); setLoading(true); setReload(n => n + 1)
        }
        previous = build?.state
        if (build && ACTIVE.includes(build.state)) timer = window.setTimeout(() => void poll(), build.state === 'paused' ? 3000 : 1000)
      } catch (e) { if (!stopped) setError(e instanceof Error ? e.message : String(e)) }
    }
    void poll()
    return () => { stopped = true; window.clearTimeout(timer) }
  }, [watch])
  async function reparse(body: { mail_ids?: number[]; missing?: Missing }) {
    setStarting(true); setError('')
    try { await request('/quote-failures/reparse', body) } catch (e) { setError(e instanceof Error ? e.message : String(e)) } finally { setStarting(false); setWatch(n => n + 1) }
  }
  function select(key: string) {
    setError(''); setDetail(null); setRestoredDetail(null); setSelected(key)
  }
  function reset() {
    select(''); setPage(null); setRestored(null); setLoading(true)
  }
  async function more() {
    setLoading(true); setError('')
    try {
      if (mode === 'failed' && page?.next_cursor) {
        const next = await request<Page>(`/quote-failures?${filter ? `missing=${filter}&` : ''}cursor=${encodeURIComponent(page.next_cursor)}`)
        setPage({ ...next, items: [...page.items, ...next.items] })
      } else if (restored?.next_cursor) {
        const next = await request<RestoredPage>(`/quote-failures/restored?cursor=${encodeURIComponent(restored.next_cursor)}`)
        setRestored({ ...next, items: [...restored.items, ...next.items] })
      }
    } catch (e) { setError(String(e)) } finally { setLoading(false) }
  }
  return <section className="quote-failures">
    <div className="actions"><button disabled={loading} aria-pressed={mode === 'failed'} onClick={() => { if (mode !== 'failed') { reset(); setMode('failed') } }}>복원 실패</button><button disabled={loading} aria-pressed={mode === 'restored'} onClick={() => { if (mode !== 'restored') { reset(); setMode('restored') } }}>복원된 메일</button><button disabled={loading} onClick={() => { reset(); setReload(n => n + 1) }}>새로고침</button></div>
    {error && <p className="error" role="alert">{error}</p>}
    {mode === 'failed' && page && <div className="actions"><button disabled={loading} aria-pressed={!filter} onClick={() => { if (filter) { reset(); setFilter('') } }}>전체 {page.counts.total}</button>{(['sender', 'sent', 'to'] as const).map(key => <button disabled={loading} key={key} aria-pressed={filter === key} onClick={() => { if (filter !== key) { reset(); setFilter(key) } }}>{LABEL[key]} {page.counts[key]}</button>)}</div>}
    {mode === 'failed' && page && <div className="actions"><button disabled={loading || reparsing || !page.mail_counts[filter || 'total']} onClick={() => void reparse(filter ? { missing: filter } : {})}>다시 파싱</button><span>대상 메일 {page.mail_counts[filter || 'total']}통</span>{!!page.counts.absent_in_source && <span>· 빠진 항목이 원본에 없는 인용 {page.counts.absent_in_source}개는 목록에서 뺐습니다</span>}</div>}
    {mode === 'failed' && job && <p role="status" className="reparse-status">{reparseLine(job)}</p>}
    {loading && <p role="status">불러오는 중…</p>}
    <div className="quote-diagnostics-layout"><div aria-label="인용 진단 목록">
      {mode === 'failed' ? page?.items.map(item => <button className="quote-diagnostic-row" aria-pressed={selected === `${item.mail_id}/${item.seq}`} key={`${item.mail_id}/${item.seq}`} onClick={() => select(`${item.mail_id}/${item.seq}`)}><strong>{item.subject || '제목 없음'}</strong><span>{item.sender_name || item.sender_address || '알 수 없음'} · {item.sent_at || '시각 없음'}</span><span>{item.missing.map(key => <span className="badge" key={key}>{LABEL[key]} </span>)}</span><span>{item.header_raw.split('\n')[0] || '머리글 없음'}</span></button>) : restored?.items.map(item => <button className="quote-diagnostic-row" aria-pressed={selected === String(item.id)} key={item.id} onClick={() => select(String(item.id))}><strong>{item.subject || '제목 없음'}</strong><span>{item.sender_name || item.sender_address || '알 수 없음'} · {item.sent_at || '시각 없음'}</span><span>인용한 메일 {item.parent_count}통</span></button>)}
      {!loading && (mode === 'failed' ? page?.items.length === 0 : restored?.items.length === 0) && <p>해당 인용이 없습니다.</p>}
      {(mode === 'failed' ? page?.next_cursor : restored?.next_cursor) && <button disabled={loading} onClick={() => void more()}>더 보기</button>}
    </div><div aria-label="인용 진단 상세" aria-live="polite">
      {detail && <><h3>{detail.subject || '제목 없음'}</h3><p>{detail.missing.map(key => LABEL[key]).join(' · ')}</p>{detail.absent.length > 0 && <p>원본에 없음: {detail.absent.map(key => ABSENT[key]).join(' · ')}</p>}<Origin id={detail.mail_id} subject={detail.subject} sender={person({ name: detail.sender_name, address: detail.sender_address })} sent={detail.sent_at} copies={detail.parent_copies} /><h4>저장된 머리글 읽기 결과</h4><Parsed header={detail.parsed} /><h4>머리글 원문</h4><pre>{detail.header_raw || '머리글 없음'}</pre><SourceView source={detail} /><div className="actions"><button onClick={() => saveText(`quote-failure-${detail.mail_id}-${detail.seq}.txt`, failureReport(detail))}>실패 부분 받기</button>{detail.source_html && <button onClick={() => saveText(`mail-${detail.mail_id}-source.txt`, detail.source_html ?? '')}>원본 HTML 전체 받기</button>}</div><p className="muted">받은 파일에는 회사 메일 원문과 주소가 들어 있습니다. 밖으로 보낼 때 주의하세요.</p><div className="actions"><a href={`/mail/${detail.mail_id}`} target="_blank" rel="noreferrer">원래 메일 열기</a><button disabled={reparsing} onClick={() => void reparse({ mail_ids: [detail.mail_id] })}>이 메일 다시 파싱</button></div></>}
      {restoredDetail && <><h3>{restoredDetail.subject || '제목 없음'}</h3>{restoredDetail.parents.map((parent, index) => <article key={`${parent.parent_id}/${index}`}><Origin id={parent.parent_id} subject={parent.parent_subject} sender={person({ name: parent.parent_sender_name, address: parent.parent_sender_address })} sent={parent.parent_sent_at} copies={parent.parent_copies} /><h4>제목 비교</h4><table><tbody><tr><th>저장된 제목</th><td>{value(restoredDetail.subject)}</td></tr><tr><th>머리글 원문의 제목 줄</th><td><pre>{subjectLines(parent.stored_header.raw)}</pre></td></tr><tr><th>원본 다시 읽은 제목</th><td>{value(parent.parsed_header.subject)}</td></tr></tbody></table><h4>저장된 머리글 읽기 결과</h4><Parsed header={parent.stored_header} /><h4>머리글 원문</h4><pre>{parent.stored_header.raw}</pre><SourceView source={parent} /><a href={`/mail/${parent.parent_id}`} target="_blank" rel="noreferrer">원래 메일 열기</a></article>)}</>}
      {!selected && <p className="muted">목록에서 인용을 선택하세요.</p>}
    </div></div>
  </section>
}
