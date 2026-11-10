import { useEffect, useState } from 'react'
import { BuildProgress } from './build.tsx'
import { request } from './http.ts'

type State = 'indexed' | 'record_only' | 'excluded'
type Condition = { kind: string; values: string[] }
type Rule = { id?: number; name: string; enabled: boolean; conditions: Condition[]; exceptions: Condition[]; state: State }
type Preview = { count: number; items: { id: number; sent_at: string | null; sender_name: string | null; sender_address: string | null; subject: string | null }[] }
type ApplyPreview = { count: number; llm_count: number; protected_count: number }
const LABEL: Record<State, string> = { indexed: '등재', record_only: '기록 전용', excluded: '제외' }
const KINDS = [
  ['sender', '보낸 사람(주소·도메인·이름)', true], ['recipient', '받는 사람 또는 참조(주소·이름)', true],
  ['only_me', '나에게만 보낸 메일', false], ['to_me', '받는 사람 칸에 내가 있음', false], ['cc_me', '참조 칸에 내가 있음', false],
  ['subject', '제목에 포함', true], ['body', '본문(새 본문)에 포함', true], ['subject_or_body', '제목 또는 본문에 포함', true],
  ['has_attachment', '첨부 있음(인라인 제외)', false], ['attachment_name', '첨부 이름에 포함', true], ['folder', 'Outlook 폴더 경로에 포함', true],
] as const
const blank = (): Rule => ({ name: '', enabled: true, conditions: [], exceptions: [], state: 'indexed' })

async function mutate(url: string, method: string, body?: unknown) {
  const res = await fetch(`/api${url}`, { method, headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
  if (!res.ok) {
    const data = await res.json() as { detail?: unknown }
    throw new Error(typeof data.detail === 'string' ? data.detail : '입력을 확인하세요. 값은 20개까지, 각각 200자 이내입니다.')
  }
}

function Conditions({ title, items, onChange }: { title: string; items: Condition[]; onChange: (items: Condition[]) => void }) {
  return <fieldset><legend>{title}</legend>{KINDS.map(([kind, label, text]) => {
    const item = items.find((c) => c.kind === kind)
    return <div key={kind} className="rule-condition"><label>
      <input type="checkbox" checked={!!item} onChange={(e) => onChange(e.target.checked ? [...items, { kind, values: text ? [''] : [] }] : items.filter((c) => c.kind !== kind))} />{label}
    </label>{item && text && <input aria-label={`${title}: ${label} 값`} value={item.values.join(';')} maxLength={4019} placeholder="값 여러 개는 ;로 구분" onChange={(e) => onChange(items.map((c) => c.kind === kind ? { ...c, values: e.target.value.split(';') } : c))} />}</div>
  })}</fieldset>
}

export function RulesView() {
  const [rules, setRules] = useState<Rule[]>([])
  const [editing, setEditing] = useState<Rule | null>(null)
  const [preview, setPreview] = useState<Preview | null>(null)
  const [applyPreview, setApplyPreview] = useState<ApplyPreview | null>(null)
  const [deleting, setDeleting] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const reload = async () => { setRules((await request<{ items: Rule[] }>('/rules')).items) }
  useEffect(() => { void request<{ items: Rule[] }>('/rules').then((d) => setRules(d.items)).catch((e: unknown) => setError(String(e))) }, [])
  const change = (rule: Rule) => { setEditing(rule); setPreview(null); setMessage(''); setError('') }
  const act = async (action: () => Promise<void>) => {
    setBusy(true); setError(''); setMessage('')
    try { await action() } catch (e) { setError(String(e)) } finally { setBusy(false) }
  }
  const move = async (index: number, delta: number) => {
    const ids = rules.map((r) => r.id)
    ;[ids[index], ids[index + delta]] = [ids[index + delta], ids[index]]
    await request('/rules/reorder', { ids }); await reload(); setApplyPreview(null)
  }
  const save = async () => {
    if (!editing) return
    await mutate(editing.id ? `/rules/${editing.id}` : '/rules', editing.id ? 'PUT' : 'POST', editing)
    await reload(); setEditing(null); setPreview(null); setApplyPreview(null); setMessage('규칙을 저장했습니다. 기존 메일에도 적용하려면 아래 버튼을 누르세요.')
  }
  return <section>
    <p className="muted">켜진 규칙을 위에서부터 검사하고 처음 맞는 규칙 하나만 적용합니다. 직접 지정과 판단 응답은 우선합니다.</p>
    <div className="actions"><button disabled={busy} onClick={() => change(blank())}>새 규칙</button></div>
    {error && <p role="alert" className="error">{error}</p>}{message && <p role="status" className="hint">{message}</p>}
    {rules.length === 0 ? <p>저장된 등재 규칙이 없습니다.</p> : <table className="list"><thead><tr><th>켜기</th><th>이름</th><th>동작</th><th>순서·관리</th></tr></thead><tbody>{rules.map((r, i) => <tr key={r.id}>
      <td><input type="checkbox" aria-label={`${r.name} 켜기`} disabled={busy} checked={r.enabled} onChange={(e) => { const enabled = e.target.checked; void act(async () => { await mutate(`/rules/${r.id}`, 'PUT', { ...r, enabled }); await reload(); setApplyPreview(null) }) }} /></td>
      <td>{r.name}</td><td>{LABEL[r.state]}</td><td className="actions">
        <button aria-label={`${r.name} 위로`} disabled={busy || i === 0} onClick={() => void act(() => move(i, -1))}>위</button>
        <button aria-label={`${r.name} 아래로`} disabled={busy || i === rules.length - 1} onClick={() => void act(() => move(i, 1))}>아래</button>
        <button disabled={busy} onClick={() => change(structuredClone(r))}>고치기</button>
        {deleting === r.id ? <><span>이 규칙을 지울까요?</span><button disabled={busy} onClick={() => void act(async () => { await mutate(`/rules/${r.id}`, 'DELETE'); setDeleting(null); if (editing?.id === r.id) setEditing(null); await reload(); setApplyPreview(null) })}>삭제 확인</button><button disabled={busy} onClick={() => setDeleting(null)}>취소</button></> : <button disabled={busy} onClick={() => setDeleting(r.id!)}>지우기</button>}
      </td></tr>)}</tbody></table>}
    {editing && <form className="card setup-form" onSubmit={(e) => { e.preventDefault(); void act(save) }}>
      <h3>{editing.id ? '규칙 고치기' : '새 등재 규칙'}</h3>
      <fieldset disabled={busy}><label>규칙 이름<input required maxLength={100} value={editing.name} onChange={(e) => change({ ...editing, name: e.target.value })} /></label>
      <label><input type="checkbox" checked={editing.enabled} onChange={(e) => change({ ...editing, enabled: e.target.checked })} />이 규칙 켜기</label>
      <p className="muted">조건은 모두 일치해야 합니다. 값은 ;로 구분하며 하나라도 포함되면 일치합니다(대소문자 무시). 값은 최대 20개·각 200자입니다. 내 주소는 보낸 편지함 사본에서 찾습니다.</p>
      <Conditions title="조건" items={editing.conditions} onChange={(conditions) => change({ ...editing, conditions })} />
      <details><summary>예외(하나라도 맞으면 적용 안 함)</summary><Conditions title="예외" items={editing.exceptions} onChange={(exceptions) => change({ ...editing, exceptions })} /></details>
      <fieldset><legend>동작</legend>{(Object.keys(LABEL) as State[]).map((state) => <label key={state}><input type="radio" name="rule-state" checked={editing.state === state} onChange={() => change({ ...editing, state })} />{LABEL[state]}</label>)}</fieldset>
      <div className="actions"><button type="button" onClick={() => void act(async () => { setPreview(await request<Preview>('/rules/preview', editing)) })}>미리보기</button><button type="submit" disabled={!editing.name.trim() || editing.conditions.length === 0}>저장</button><button type="button" onClick={() => { setEditing(null); setPreview(null) }}>편집 취소</button></div>
      </fieldset>
      {preview && <section aria-label="미리보기 결과"><h4>조건에 맞는 메일 {preview.count}통</h4><p className="muted">최근 20통까지 표시합니다. 다른 규칙과 직접 지정은 이 일치 수에 반영하지 않습니다.</p><ul className="mails">{preview.items.map((m) => <li key={m.id}><span className="date">{m.sent_at ? new Date(m.sent_at).toLocaleDateString('ko-KR') : '날짜 없음'}</span> {m.sender_name || m.sender_address} · {m.subject || '(제목 없음)'}</li>)}</ul></section>}
    </form>}
    <section className="card"><h3>기존 메일에 적용</h3><p>저장된 최신 규칙으로 기존 메일 전체를 다시 판정하고 검색에 반영합니다. 다른 빌드가 진행 중이면 기다립니다.</p>
      <div className="actions"><button disabled={busy} onClick={() => void act(async () => { setApplyPreview(await request<ApplyPreview>('/rules/apply-preview')) })}>적용 범위·LLM 필요 수 확인</button>
      <button disabled={busy || editing !== null} onClick={() => void act(async () => { const result = await request<{ id: number }>('/builds', { kind: 'rules' }); setMessage(`등재 규칙 적용 작업 #${result.id}을 대기열에 넣었습니다.`); setRevision((v) => v + 1) })}>지금 기존 메일에 적용</button></div>
      {editing && <p className="muted">편집을 저장하거나 취소한 뒤 적용하세요.</p>}
      {applyPreview && <p role="status">전체 {applyPreview.count}통 · 직접 지정·판단 응답 유지 {applyPreview.protected_count}통 · LLM 필요 예상 {applyPreview.llm_count}통(실행 중 재사용으로 줄 수 있음)</p>}
    </section><BuildProgress key={revision} />
  </section>
}
