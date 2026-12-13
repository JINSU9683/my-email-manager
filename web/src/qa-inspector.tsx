import { useState } from 'react'
import { indexToolActivity, type QaEvent, type QaFailure } from './qa-events'

const groups = {
  전체: () => true,
  모델: (e: QaEvent) => ['model_start', 'model_end', 'tokens', 'context'].includes(e.type),
  도구: (e: QaEvent) => /^(tool_|skill_|subagent_)/.test(e.type),
  생성: (e: QaEvent) => /^(draft|thinking_|assistant_|verify)/.test(e.type),
}

export function TurnInspector({ id, events, connection, truncated, onInspect, failure }: { failure?: QaFailure | null; onInspect: (trigger: HTMLElement, seq?: number) => void; id: number; events: QaEvent[]; connection?: string; truncated?: boolean }) {
  const [open, setOpen] = useState(false)
  const [group, setGroup] = useState<keyof typeof groups>('전체')
  const [limit, setLimit] = useState(50)
  // tokens는 누적 스냅샷이다. 도구별 사용량과 합산하지 않는다.
  const problem = failure ?? events.findLast(e => e.failure)?.failure
  const usage = events.findLast(e => e.type === 'tokens')
  const names = new Map<number, string>()
  if (open) {
    const tools = indexToolActivity(events)
    for (const e of events) {
      const end = tools.get(e.seq)?.end
      if (end && e.name) names.set(end.seq, e.name)
    }
  }
  const rows = open ? events.filter(groups[group]) : []
  const count = (type: string) => events.filter(e => e.type === type).length
  const metrics = [
    ['모델 호출', count('model_start')], ['도구 호출', count('tool_start')],
    ['입력 토큰', usage?.input], ['캐시 입력', usage?.cached_input], ['출력 토큰', usage?.output],
  ] as const
  return <section className="qa-inspector" aria-label="실행 진단">
    <header><strong>턴 #{id}</strong>{connection && <span className="qa-transport">{connection}</span>}<span>{truncated ? '일부 기록만 표시' : '수신 기록 기준'}</span>
      <button className="qa-open-calls" onClick={e => onInspect(e.currentTarget)}>호출 상세</button></header>
    {problem && <button className="qa-call-error" onClick={e => onInspect(e.currentTarget)}>{problem.code} · {problem.cause ?? problem.stage ?? '실패 정보'}</button>}
    <dl>{metrics.map(([label, value]) => <div key={label}><dt>{label}</dt>
      <dd>{events.length && value !== undefined ? value.toLocaleString('ko-KR') : '—'}</dd></div>)}</dl>
    <details onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>이벤트 {events.length.toLocaleString('ko-KR')}개</summary>
      {open && <>
        <div className="qa-event-filter">{(Object.keys(groups) as (keyof typeof groups)[]).map(name =>
          <button key={name} aria-pressed={group === name} onClick={() => { setGroup(name); setLimit(50) }}>{name}</button>)}</div>
        {!rows.length && <p>이 항목에 기록된 이벤트가 없습니다.</p>}
        {!!rows.length && <div className="qa-event-scroll">
          {rows.length > limit && <button onClick={() => setLimit(limit + 50)}>이전 이벤트 더 보기</button>}
          <table><thead><tr><th>순서</th><th>경과</th><th>이벤트</th><th>단계·도구</th><th>상태</th></tr></thead>
            <tbody>{rows.slice(-limit).map(e => <tr key={e.seq}>
              <td>{e.seq}</td><td>{e.t.toFixed(2)}s</td><td>{['model_start', 'tool_start', 'subagent_step'].includes(e.type) && (e.type !== 'subagent_step' || e.status === 'running')
                ? <button onClick={click => onInspect(click.currentTarget, e.seq)}>{e.type}</button> : e.type}</td><td>{e.name ?? names.get(e.seq) ?? e.stage ?? e.node ?? (e.call ? '#' + e.call : '—')}</td>
              <td>{e.status ?? e.outcome ?? e.code ?? (e.reset ? '초기화' : e.text ? e.text.length + '자' : '—')}</td>
            </tr>)}</tbody>
          </table>
        </div>}
      </>}
    </details>
  </section>
}
