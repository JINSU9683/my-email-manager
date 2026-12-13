import { useCallback, useEffect, useState } from 'react'
import { request } from './http.ts'
import { usePoll } from './hooks/use-poll.ts'
import { duration } from './lib/duration.ts'
import { FieldHint, Titled } from './info.tsx'

// 가져오기 시작일(초기 구축 설계 "가져오기 시작일"): 모든 PST·Outlook에 같은 날짜 하나.
type Days = Record<string, number>
type ScanSource = { id: number; kind: string; name: string; status: string; count?: number; dateless?: number; oldest?: string | null; newest?: string | null }
type ScanResult = { scanned_at: string; sources: ScanSource[]; days: Days; dateless: number }
type StartDate = {
  date: string | null; scan: ScanResult | null; stored: { days: Days; dateless: number }
  speeds: { capture_seconds: number; pipeline_seconds: number; scan_seconds: number; measured: boolean }; first_batch: number
}
type ScanStatus = { state: 'idle' | 'running' | 'done' | 'stopped' | 'failed'; done: number; total: number; error: string | null; result?: ScanResult | null }

const SOURCE_STATUS: Record<string, string> = { unavailable: 'Outlook 확인 안 됨(꺼져 있음)', locked: 'Outlook이 사용 중이라 확인 안 됨', error: '읽지 못함' }
const SHORTCUTS: [string, number][] = [['최근 6개월', 6], ['최근 1년', 12], ['최근 3년', 36]]

const pad = (n: number) => String(n).padStart(2, '0')
const localDate = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
// 바로가기는 누른 날 기준의 고정 날짜를 넣는다(규칙을 저장하지 않는다).
function monthsAgo(months: number, today = new Date()) {
  const d = new Date(today.getFullYear(), today.getMonth() - months, today.getDate())
  return localDate(d)
}
const count = (days: Days, from: string | null, before = false) =>
  Object.entries(days).reduce((sum, [day, n]) => sum + ((from === null ? !before : before ? day < from : day >= from) ? n : 0), 0)
const number = (n: number) => n.toLocaleString('ko-KR')

export function StartDatePanel({ inWizard = false, onReadyChange }: { inWizard?: boolean; onReadyChange?: (ready: boolean) => void }) {
  const [data, setData] = useState<StartDate | null>(null)
  const [input, setInput] = useState<string | null>(null)
  const [scan, setScan] = useState<ScanStatus | null>(null)
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const [dateConfirmed, setDateConfirmed] = useState(true)
  const load = useCallback(async () => { try { setData(await request<StartDate>('/settings/start-date')) } catch (e) { setMessage(String(e)) } }, [])
  const [today] = useState(() => localDate(new Date()))
  useEffect(() => {
    void request<StartDate>('/settings/start-date').then(setData).catch((e: unknown) => setMessage(String(e)))
    void request<ScanStatus>('/sources/scan').then(setScan).catch(() => {})
  }, [])
  useEffect(() => {
    onReadyChange?.(data !== null && dateConfirmed)
  }, [data, dateConfirmed, onReadyChange])
  const running = scan?.state === 'running'
  usePoll(
    async (signal) => {
      try {
        const status = await request<ScanStatus>('/sources/scan', undefined, signal)
        if (signal.aborted) return
        setScan(status)
        if (status.state !== 'running') void load()
      } catch {
        // 일시적 폴링 오류는 무시한다.
      }
    },
    { enabled: running, intervalMs: 1000, immediate: false },
  )

  const saved = data?.date ?? null
  const value = input ?? saved ?? ''
  const from = value || null
  const save = async (next: string | null) => {
    if (inWizard) {
      onReadyChange?.(false)
      setDateConfirmed(false)
    }
    setPending(true); setMessage(inWizard ? '가져오기 시작일을 저장하는 중입니다.' : '')
    try {
      const result = await request<{ date: string | null; build: number | null }>('/settings/start-date', { date: next })
      setData(current => current && { ...current, date: result.date })
      setDateConfirmed(true)
      setInput(null); await load()
      const later = saved === null ? next !== null : next !== null && next > saved
      setMessage(result.build ? `지금 가져오기(#${result.build})를 시작했습니다. 빠졌던 메일을 가져오며 진행은 가져오기 탭에서 볼 수 있습니다.`
        : inWizard ? (next ? `${next}부터 가져옵니다.` : '모든 메일을 가져옵니다.')
          : later ? '저장했습니다. 이미 가져온 메일은 지우지 않고 검색·질문·메일함에서 숨깁니다.' : '저장했습니다.')
    } catch (e) { setMessage(inWizard ? `${e} 시작일 또는 전체를 다시 선택해 저장하세요.` : String(e)) }
    finally { setPending(false) }
  }
  // 마법사에서는 고르면 바로 저장한다(저장 버튼을 놓쳐 전부 가져오는 일을 막는다). 설정에서는 저장을 눌러야 적용한다.
  const choose = (next: string | null) => { if (inWizard) void save(next); else setInput(next ?? '') }
  const startScan = async () => {
    setMessage('')
    try { setScan(await request<ScanStatus>('/sources/scan', {})) } catch (e) { setMessage(String(e)) }
  }
  const stopScan = async () => { try { await request('/sources/scan/stop', {}) } catch (e) { setMessage(String(e)) } }

  const result = data?.scan ?? null
  const stored = data?.stored ?? { days: {}, dateless: 0 }
  // 가져올 메일: 확인 결과 중 기간 안 수에서 이미 가진 같은 기간 메일 수를 뺀다(0 아래로 내리지 않음).
  const found = result ? count(result.days, from) + (from ? 0 : result.dateless) : null
  const have = count(stored.days, from) + (from ? 0 : stored.dateless)
  const toImport = found === null ? null : Math.max(0, found - have)
  const hidden = from ? count(stored.days, from, true) + stored.dateless : 0
  const speeds = data?.speeds
  const firstBatch = Math.min(toImport ?? 0, data?.first_batch ?? 200)
  // 처음 가져오기는 날짜만 훑은 뒤 첫 배치만 본문까지 읽는다. 설정의 "지금 가져오기"는 원본을 먼저 모두 읽는다.
  const scanned = result ? count(result.days, null) + result.dateless : 0
  const estimate = toImport !== null && speeds ? {
    ready: inWizard
      ? scanned * speeds.scan_seconds + firstBatch * (speeds.capture_seconds + speeds.pipeline_seconds)
      : toImport * speeds.capture_seconds + firstBatch * speeds.pipeline_seconds,
    total: toImport * (speeds.capture_seconds + speeds.pipeline_seconds),
  } : null
  const changed = !inWizard && input !== null && (input || null) !== saved

  return <section className="card setup-form" aria-label="가져오기 시작일"><Titled title="가져오기 시작일">
    <p>모든 PST와 Outlook에 같은 날짜를 씁니다. 그날부터 지금까지의 메일(받은 날짜, 없으면 보낸 날짜)을 가져옵니다. 비워 두면 전부 가져옵니다.</p></Titled>
    <div className="actions" role="group" aria-label="바로가기">{SHORTCUTS.map(([label, months]) => <button key={label} disabled={pending || !data} onClick={() => choose(monthsAgo(months))}>{label}</button>)}<button disabled={pending || !data} onClick={() => choose(null)}>전체</button></div>
    <label>시작일<input type="date" value={value} max={today} disabled={pending || !data} onChange={(e) => choose(e.target.value || null)} />{!inWizard && <FieldHint className="hint">시작일을 앞당기거나 비우면 저장할 때 빠졌던 메일을 바로 가져옵니다.</FieldHint>}</label>
    {inWizard && !data && message && <button onClick={() => { setMessage(''); void load() }}>시작일 다시 불러오기</button>}
    <p role="status">{from ? `${from}부터 가져옵니다` : '전체 기간을 가져옵니다'}
      {toImport !== null && ` · 가져올 원본 메일 약 ${number(toImport)}통`}
      {estimate && ` · 검색 시작까지 ${duration(estimate.ready)} · 전체 처리 ${duration(estimate.total)}`}
      {estimate && speeds && ` (${speeds.measured ? '이 PC에서 잰 속도' : '기준 속도로 넉넉히 잡은 값 · 실제로는 더 빠를 수 있음'}, AI 정리 제외)`}
      {!result && inWizard && ' · 아래 확인을 누르면 가져올 메일 수와 예상 시간이 나옵니다'}</p>
    {!inWizard && hidden > 0 && <p className="hint">{changed ? '저장하면 ' : ''}이미 가져온 메일 중 {number(hidden)}통은 시작일 전(또는 날짜 없음)이라 검색·질문·메일함에서 숨{changed ? '깁니다' : '기고 있습니다'}. 지우지는 않습니다.</p>}
    {changed && <div className="actions"><button className="settings-primary" disabled={pending} onClick={() => void save(input || null)}>가져오기 시작일 저장</button></div>}
    <Titled as="h4" title={inWizard ? '확인' : '가져올 메일 수와 예상 시간'}>
    <p className="hint">{inWizard ? 'PST를 모두 추가한 뒤 누르세요. ' : ''}등록한 PST 전부와 Outlook 감시 폴더(Outlook이 켜져 있을 때만)를 훑어 날짜별 메일 수를 셉니다. 본문은 읽지 않습니다. 누르지 않아도 진행할 수 있습니다.</p></Titled>
    <div className="actions">{running ? <><span role="status">확인하는 중 · {number(scan.done)}{scan.total ? ` / ${number(scan.total)}` : ''}통</span><button onClick={() => void stopScan()}>중지</button></> : <button disabled={pending} onClick={() => void startScan()}>{result ? '다시 확인' : inWizard ? '확인' : '예상 시간 확인'}</button>}</div>
    {scan?.state === 'stopped' && <p role="status">확인을 중지했습니다.</p>}
    {scan?.state === 'failed' && <p className="error">확인하지 못했습니다: {scan.error}</p>}
    {result && <div className="table-scroll"><table className="list"><thead><tr><th>가져올 곳</th><th>메일 수</th><th>기간</th></tr></thead><tbody>
      {result.sources.map((source) => <tr key={source.id}><td>{source.name}<div className="reason">{source.kind === 'pst' ? 'PST' : 'Outlook'}</div></td>
        {source.status === 'ok' ? <><td>{number(source.count ?? 0)}통{source.dateless ? <div className="reason">날짜 없음 {number(source.dateless)}통</div> : null}</td><td>{source.oldest ? `${source.oldest} ~ ${source.newest}` : '—'}</td></> : <td colSpan={2}>{SOURCE_STATUS[source.status] ?? source.status}</td>}</tr>)}
      <tr><td>합계</td><td>{number(count(result.days, null) + result.dateless)}통</td><td>{new Date(result.scanned_at).toLocaleString('ko-KR')}에 확인</td></tr>
    </tbody></table></div>}
    {message && <p role="status">{message}</p>}
  </section>
}

// 메일 원천 탭: 현재 시작일만 읽기 전용으로 보이고 설정으로 안내한다.
export function StartDateNote() {
  const [date, setDate] = useState<string | null | undefined>(undefined)
  useEffect(() => { void request<StartDate>('/settings/start-date').then((value) => setDate(value.date)).catch(() => {}) }, [])
  if (date === undefined) return null
  return <p className="hint">가져오기 시작일: {date ?? '전체'} · 설정 → 일반에서 바꿀 수 있습니다</p>
}
