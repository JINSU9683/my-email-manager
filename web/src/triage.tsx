import { useCallback, useEffect, useState } from 'react'
import { MailListContent } from './mail-list.tsx'

// 판단함·제외함 화면(docs/design-docs/triage-design.md)

type State = 'indexed' | 'record_only' | 'excluded'
type Choice = State | 'other'

const STATE_LABEL: Record<State, string> = {
  indexed: '등재',
  record_only: '기록 전용',
  excluded: '제외',
}
const STATE_HELP: Record<State, string> = {
  indexed: '검색·요약·회신 대상',
  record_only: '검색만(요약·회신 제외)',
  excluded: '검색에서도 뺌',
}

type DecisionMail = { id: number; subject: string | null; sent_at: string | null; reason: string | null; rule_name: string | null }
type Decision = {
  id: number
  title: string
  sender: string
  default_state: State
  expires_at: string | null
  mail_count: number
  mails: DecisionMail[]
  suggested: State | null
}
type MergeDecision = {
  id: number
  state: 'pending' | 'approved'
  source_title: string | null
  representative_title: string | null
  source_date: string | null
  representative_date: string | null
  source_count: number
  representative_count: number
  restored_count: number
  evidence_count: number
  duplicate_count: number
  source_mail_id: number | null
  representative_mail_id: number | null
}
type ExcludedMail = {
  rule_name: string | null
  id: number
  subject: string | null
  sender_name: string | null
  sender_address: string | null
  sent_at: string | null
  source: string | null
  reason: string | null
  decided_at: string | null
  recent: boolean
}

const SOURCE_LABEL: Record<string, string> = {
  user: '직접 제외',
  decision: '판단 응답',
  llm: '자동 제외(AI 판정)',
  rule: '보낸 사람 규칙',
}

function localDate(iso: string | null): string {
  if (!iso) return ''
  return new Date(iso).toLocaleString('ko-KR', { dateStyle: 'medium', timeStyle: 'short' })
}

async function postJson(url: string, body: unknown): Promise<void> {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(`${res.status}`)
}

function useLoad<T>(url: string): { data: T | null; error: boolean; reload: () => void } {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState(false)
  const reload = useCallback(() => {
    fetch(url)
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error(String(res.status)))))
      .then((d: T) => {
        setData(d)
        setError(false)
      })
      .catch(() => setError(true))
  }, [url])
  useEffect(reload, [reload])
  return { data, error, reload }
}

function DecisionCard({ item, onDone }: { item: Decision; onDone: () => void }) {
  const [rule, setRule] = useState(item.suggested !== null)
  const [other, setOther] = useState(false)
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)

  const answer = (choice: Choice) => {
    setBusy(true)
    postJson(`/api/decisions/${item.id}/answer`, { choice, note: note || null, make_rule: rule })
      .then(onDone)
      .catch(() => setFailed(true))
      .finally(() => setBusy(false))
  }

  return (
    <article className="card">
      <h3>{item.title}</h3>
      <p className="muted">
        {item.sender} · 메일 {item.mail_count}통 · 응답 전에는 <strong>{STATE_LABEL[item.default_state]}</strong>
        {item.expires_at ? ` · ${localDate(item.expires_at)}까지` : ''}
      </p>
      <ul className="mails">
        {item.mails.map((m) => (
          <li key={m.id}>
            <MailListContent sender={item.sender} subject={m.subject} date={m.sent_at}
              preview={m.reason || ''} details={m.rule_name ? <span>규칙: {m.rule_name}</span> : undefined} />
          </li>
        ))}
        {item.mail_count > item.mails.length && <li className="muted">외 {item.mail_count - item.mails.length}통</li>}
      </ul>
      {item.suggested && (
        <p className="hint">지난번에도 이 보낸 사람을 {STATE_LABEL[item.suggested]}(으)로 답했습니다.</p>
      )}
      <div className="choices">
        {(Object.keys(STATE_LABEL) as State[]).map((s) => (
          <button key={s} type="button" disabled={busy} onClick={() => answer(s)} title={STATE_HELP[s]}>
            {STATE_LABEL[s]}
            <small>{STATE_HELP[s]}</small>
          </button>
        ))}
        <button type="button" disabled={busy} onClick={() => setOther(!other)}>
          기타
          <small>직접 적기(기본값 유지)</small>
        </button>
      </div>
      {other && (
        <div className="other">
          <textarea value={note} maxLength={2000} onChange={(e) => setNote(e.target.value)} placeholder="메모" />
          <button type="button" disabled={busy || !note.trim()} onClick={() => answer('other')}>
            메모 남기기
          </button>
        </div>
      )}
      <label className="rule">
        <input type="checkbox" checked={rule} onChange={(e) => setRule(e.target.checked)} /> 앞으로 이 보낸 사람은
        항상 이렇게 처리(규칙으로 저장)
      </label>
      {failed && <p className="error">저장하지 못했습니다. 다시 시도해 주세요.</p>}
    </article>
  )
}

export function DecisionsView({ onShowExcluded }: { onShowExcluded: () => void }) {
  const { data, error, reload } = useLoad<{ items: Decision[]; waiting: number; recent_excluded: number }>(
    '/api/decisions',
  )
  const merges = useLoad<{ items: MergeDecision[] }>('/api/thread-merges')
  if (error) return <p className="error">판단함을 불러오지 못했습니다.</p>
  if (!data) return <p className="muted">불러오는 중</p>
  return (
    <section>
      <p className="muted">
        앱이 정하기 어려운 메일을 묻습니다. 하루 최대 10개, 7일 안에 답이 없으면 기본값을 유지합니다.
        {data.waiting > 0 && ` 내일 이후 물을 요청 ${data.waiting}개가 기다리고 있습니다.`}
      </p>
      {data.recent_excluded > 0 && (
        <p className="hint">
          최근 7일 동안 자동으로 제외한 메일이 {data.recent_excluded}통 있습니다.{' '}
          <a href="#excluded" onClick={onShowExcluded}>
            제외함에서 확인
          </a>
        </p>
      )}
      {data.items.length === 0 && !merges.data?.items.some((item) => item.state === 'pending') &&
        <p>지금 답할 판단 요청이 없습니다.</p>}
      {data.items.map((item) => (
        <DecisionCard key={item.id} item={item} onDone={reload} />
      ))}
      {merges.error && <p className="error">스레드 병합 요청을 불러오지 못했습니다.</p>}
      {merges.data?.items.map((item) => (
        <MergeDecisionCard key={item.id} item={item} onDone={merges.reload} />
      ))}
    </section>
  )
}

function MergeDecisionCard({ item, onDone }: { item: MergeDecision; onDone: () => void }) {
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const answer = (action: 'approved' | 'rejected' | 'undone') => {
    setBusy(true)
    setFailed(false)
    postJson(`/api/thread-merges/${item.id}`, { action })
      .then(onDone)
      .catch(() => setFailed(true))
      .finally(() => setBusy(false))
  }

  return (
    <article className="card">
      <h3>{item.state === 'pending' ? '스레드 병합 검토' : '병합한 스레드'}</h3>
      <ul>
        <li>
          {item.representative_mail_id
            ? <a href={`/mail/${item.representative_mail_id}`} target="_blank" rel="noreferrer">{item.representative_title}</a>
            : item.representative_title}
          {' · '}{localDate(item.representative_date)} · {item.representative_count}통
        </li>
        <li>
          {item.source_mail_id
            ? <a href={`/mail/${item.source_mail_id}`} target="_blank" rel="noreferrer">{item.source_title}</a>
            : item.source_title}
          {' · '}{localDate(item.source_date)} · {item.source_count}통
        </li>
      </ul>
      {item.state === 'pending' && (
        <p>같은 발송으로 확인한 인용 {item.evidence_count}건 · 병합 시 정리할 복원본 {item.duplicate_count}통</p>
      )}
      {item.restored_count > 0 && <p>중복 복원본 {item.restored_count}통을 정리했습니다.</p>}
      <div className="choices">
        {item.state === 'pending' ? <>
          <button type="button" disabled={busy} onClick={() => answer('approved')}>합치기</button>
          <button type="button" disabled={busy} onClick={() => answer('rejected')}>따로 유지</button>
        </> : <button type="button" disabled={busy} onClick={() => answer('undone')}>병합 취소</button>}
      </div>
      {failed && <p className="error">스레드 병합 상태를 바꾸지 못했습니다.</p>}
    </article>
  )
}

export function ExcludedView() {
  const { data, error, reload } = useLoad<{ items: ExcludedMail[] }>('/api/excluded')
  const [failed, setFailed] = useState(false)
  const restore = (id: number, state: State) => {
    postJson(`/api/mails/${id}/triage`, { state })
      .then(reload)
      .catch(() => setFailed(true))
  }
  if (error) return <p className="error">제외함을 불러오지 못했습니다.</p>
  if (!data) return <p className="muted">불러오는 중</p>
  return (
    <section>
      <p className="muted">
        제외한 메일은 검색·요약에서 빠집니다. 원본은 지우지 않으므로 언제든 되돌릴 수 있습니다. AI가 자동으로
        제외한 메일은 다음 날 아침 알림으로 알려 드리고 &quot;새로&quot;로 표시합니다.
      </p>
      {failed && <p className="error">되돌리지 못했습니다. 다시 시도해 주세요.</p>}
      {data.items.length === 0 ? (
        <p>제외한 메일이 없습니다.</p>
      ) : (
        <div className="table-scroll"><table className="list excluded-list">
          <thead>
            <tr>
              <th>메일</th>
              <th>제외한 이유</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {data.items.map((m) => (
              <tr key={m.id}>
                <td><MailListContent sender={m.sender_name || m.sender_address || '(보낸 사람 없음)'}
                  senderTitle={[m.sender_name, m.sender_address].filter(Boolean).join(' · ')}
                  subject={m.subject} date={m.sent_at} preview={m.reason || (m.rule_name ? `규칙: ${m.rule_name}` : SOURCE_LABEL[m.source ?? ''] ?? '등재 규칙')} /></td>
                <td title={m.reason ?? ''}>
                  {m.recent && <span className="new">새로</span>}
                  {m.rule_name ? `규칙: ${m.rule_name}` : SOURCE_LABEL[m.source ?? ''] ?? '등재 규칙'}
                  {m.source === 'llm' && m.reason && <div className="reason">{m.reason}</div>}
                </td>
                <td className="actions">
                  <button type="button" onClick={() => restore(m.id, 'indexed')}>
                    되돌리기
                  </button>
                  <button type="button" onClick={() => restore(m.id, 'record_only')}>
                    기록 전용으로
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table></div>
      )}
    </section>
  )
}
