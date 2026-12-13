import { useEffect, useRef, useState } from 'react'
import { request } from './http.ts'
import { QaStageModels } from './qa-stage-models.tsx'
import { Stages } from './llm-settings.tsx'
import { FieldHint, Titled } from './info.tsx'

type EvidenceMode = 'grader' | 'direct'
type ParallelMode = 'auto' | 'off'
type Settings = { limits: { max_calls: number; time_limit_s: number; evidence_mode: EvidenceMode; parallel_subagents: ParallelMode; auto_compact: boolean; auto_compact_pct: number; max_concurrent: number }; trace: { enabled: boolean; directory: string; source?: 'setting' | 'env'; retention_days?: number; max_total_mb?: number }; running_turn_id: number | null }
type Metrics = { questions: number; citation_accuracy: number | null; unknown_rate: number | null; answer_accuracy: number | null; judged_accuracy?: number | null; judge_failed?: number; judge_backup?: number; unknown_accuracy: number | null; avg_seconds: number; max_seconds: number; avg_calls: number; max_calls: number; unsourced_units: number; failed: number }
type Result = Metrics & { started_at: string; finished_at: string; by_type: Record<string, Metrics> }
type Evaluation = { status: 'idle' | 'starting' | 'running' | 'done' | 'stopped' | 'failed'; done: number; total: number; result: Result | null; error: string | null }
const errorText = (e: unknown) => e instanceof Error ? e.message : String(e)
const percent = (value: number | null) => value === null ? '해당 없음' : `${(value * 100).toFixed(1)}%`
const TYPE_LABELS: Record<string, string> = {
  body: '본문', attachment: '첨부', image: '이미지', thread: '스레드', unresolved: '미해결 사항', followup: '이어 묻기', keyword: '키워드', semantic: '의미', mixed: '복합',
  person: '사람', period: '기간', english: '영어', body_fact: '본문 사실', attachment_version: '첨부 버전', docx_fact: '워드 문서', html_attachment_fact: 'HTML 첨부', image_only: '이미지', merged_table: '병합 표', message_file: '첨부 메일', multi_hop: '여러 메일 종합', noise_distractor: '비슷한 메일 구분', pdf_fact: 'PDF 문서', same_attachment: '공유 첨부', table_fact: '표의 사실', vehicle_code: '차량 코드', vehicle_context: '차량 문맥', web_link: '웹 링크', xlsx_fact: '엑셀 문서',
}
const STATUS_LABELS: Record<Evaluation['status'], string> = { idle: '아직 실행한 평가가 없습니다.', starting: '평가 준비 중', running: '평가 중', done: '평가 완료', stopped: '평가 중지됨', failed: '평가 실패' }

function AnswerEvaluation() {
  const [state, setState] = useState<Evaluation | null>(null)
  const [last, setLast] = useState<Result | null>(null)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  const [pollError, setPollError] = useState('')
  const action = useRef(false)
  const revision = useRef(0)
  useEffect(() => {
    let cancelled = false
    let inFlight = false
    const poll = async () => {
      if (inFlight || action.current) return
      inFlight = true
      const current = revision.current
      try {
        const value = await request<Evaluation>('/qa/eval')
        if (!cancelled && current === revision.current) { setState(value); if (value.result) setLast(value.result); setPollError('') }
      } catch (e) { if (!cancelled && current === revision.current) setPollError(errorText(e)) } finally { inFlight = false }
    }
    void poll()
    const timer = window.setInterval(() => void poll(), 1000)
    return () => { cancelled = true; window.clearInterval(timer) }
  }, [])
  const active = state?.status === 'starting' || state?.status === 'running'
  const run = async (stop: boolean) => {
    action.current = true; revision.current += 1
    setPending(true); setMessage('')
    try {
      const value = await request<Evaluation>(`/qa/eval${stop ? '/stop' : ''}`, {})
      setState(value); if (value.result) setLast(value.result)
    } catch (e) { setMessage(errorText(e)) } finally { action.current = false; setPending(false) }
  }
  return <section className="card setup-form" aria-label="답변 평가"><Titled title="답변 평가"><p>검색 품질 평가의 문항으로 수동 평가합니다. 평가 중에는 질문을 실행할 수 없습니다.</p></Titled>
    <div className="actions"><button disabled={!state || active || pending} onClick={() => void run(false)}>평가 실행</button><button disabled={!active || pending} onClick={() => void run(true)}>평가 중지</button></div>
    {state && <p role="status">{STATUS_LABELS[state.status]}{state.status !== 'idle' && ` · ${state.done} / ${state.total}문항`}</p>}
    {active && <progress aria-label="답변 평가 진행" value={state?.done ?? 0} max={Math.max(state?.total ?? 0, 1)} />}
    {state?.status === 'failed' && <p role="alert">답변 평가를 완료하지 못했습니다. 연결과 모델 설정을 확인한 뒤 다시 실행하세요.</p>}
    {message && <p role="alert">{message}</p>}
    {pollError && <p role="alert">{pollError}</p>}
    {last && <div className="agent-eval-result"><Titled as="h4" title="마지막 결과"><p className="muted">출처 정확도는 정답 메일이 있는 문항, 답변 정확은 정답 문자열이 있는 문항, 모름 정확은 근거 없는 문항을 대상으로 계산합니다.</p></Titled><p className="muted">{new Date(last.finished_at).toLocaleString('ko-KR')} · {last.questions}문항</p>
      <dl className="agent-metrics"><dt>출처 정확도</dt><dd>{percent(last.citation_accuracy)}</dd><dt>모름 비율</dt><dd>{percent(last.unknown_rate)}</dd><dt>평균 시간</dt><dd>{last.avg_seconds.toFixed(1)}초</dd><dt>최대 시간</dt><dd>{last.max_seconds.toFixed(1)}초</dd><dt>답변 정확</dt><dd>{percent(last.answer_accuracy)}</dd><dt>판정 정확</dt><dd>{percent(last.judged_accuracy ?? null)}{last.judge_failed ? ` · 판정 실패 ${last.judge_failed}건` : ''}{last.judge_backup ? ` · 대체 채점 ${last.judge_backup}문항` : ''}</dd><dt>모름 정확</dt><dd>{percent(last.unknown_accuracy)}</dd><dt>평균 모델 호출</dt><dd>{last.avg_calls.toFixed(1)}회</dd><dt>최대 모델 호출</dt><dd>{last.max_calls}회</dd><dt>출처 없는 사실 단위</dt><dd>{last.unsourced_units}건</dd><dt>실패</dt><dd>{last.failed}문항</dd></dl>
      <h4>유형별 결과</h4><div className="agent-table-scroll"><table><thead><tr><th>유형</th><th>문항 수</th><th>출처 정확도</th><th>모름 비율</th><th>답변 정확</th><th>판정 정확</th><th>모름 정확</th><th>평균 시간</th><th>실패</th></tr></thead><tbody>{Object.entries(last.by_type).map(([kind, row]) => <tr key={kind}><th scope="row">{TYPE_LABELS[kind] ?? kind}</th><td>{row.questions}</td><td>{percent(row.citation_accuracy)}</td><td>{percent(row.unknown_rate)}</td><td>{percent(row.answer_accuracy)}</td><td>{percent(row.judged_accuracy ?? null)}</td><td>{percent(row.unknown_accuracy)}</td><td>{row.avg_seconds.toFixed(1)}초</td><td>{row.failed}</td></tr>)}</tbody></table></div>
    </div>}
  </section>
}

export function AgentSettings() {
  const [settings, setSettings] = useState<Settings | null>(null)
  const [calls, setCalls] = useState('20')
  const [seconds, setSeconds] = useState('90')
  const [evidenceMode, setEvidenceMode] = useState<EvidenceMode>('grader')
  const [parallelMode, setParallelMode] = useState<ParallelMode>('off')
  const [autoCompact, setAutoCompact] = useState(true)
  const [compactPct, setCompactPct] = useState('100')
  const [concurrent, setConcurrent] = useState('3')
  const [revision, setRevision] = useState(0)
  const [usesCli, setUsesCli] = useState(false)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  useEffect(() => {
    let cancelled = false
    void request<Settings>('/qa/settings').then(value => {
      if (cancelled) return
      setSettings(value)
      setCalls(String(value.limits.max_calls))
      setSeconds(String(value.limits.time_limit_s))
      setEvidenceMode(value.limits.evidence_mode)
      setParallelMode(value.limits.parallel_subagents)
      setAutoCompact(value.limits.auto_compact)
      setCompactPct(String(value.limits.auto_compact_pct))
      setConcurrent(String(value.limits.max_concurrent))
    }).catch(e => { if (!cancelled) setMessage(errorText(e)) })
    return () => { cancelled = true }
  }, [])
  const [traceMessage, setTraceMessage] = useState('')
  const saveTrace = async () => {
    if (!settings || pending) return
    setPending(true)
    setTraceMessage('')
    try {
      const trace = await request<Settings['trace']>('/qa/settings/trace', { enabled: !settings.trace.enabled }, undefined, 'PUT')
      setSettings({ ...settings, trace })
      if (trace.source === 'setting') setTraceMessage('상세 기록 설정을 저장했습니다.')
    } catch (e) { setTraceMessage(errorText(e)) }
    finally { setPending(false) }
  }
  const saveLimits = async () => {
    setPending(true); setMessage('')
    try {
      setSettings(await request<Settings>('/qa/settings/limits', {
        max_calls: calls.trim() ? Number(calls) : null,
        time_limit_s: seconds.trim() ? Number(seconds) : null,
        evidence_mode: evidenceMode,
        parallel_subagents: parallelMode,
        auto_compact: autoCompact,
        auto_compact_pct: compactPct.trim() ? Number(compactPct) : null,
        max_concurrent: concurrent.trim() ? Number(concurrent) : null,
      }, undefined, 'PUT'))
      setMessage('실행 한도를 저장했습니다.')
    }
    catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  return <div className="agent-settings"><h2>에이전트</h2><div className="agent-settings-grid"><div className="llm-settings-column"><QaStageModels onChanged={() => setRevision(r => r + 1)} />
    <section className="card setup-form" aria-label="실행 한도"><h3>실행 한도</h3>
      <label>메인 에이전트 호출 상한<input type="number" min={2} max={20} step={1} disabled={!settings || pending} value={calls} onChange={e => setCalls(e.target.value)} /><FieldHint>2~20회, 기본 20회</FieldHint></label>
      <label>시간 상한(초)<input type="number" min={20} max={600} step={1} disabled={!settings || pending} value={seconds} onChange={e => setSeconds(e.target.value)} /><FieldHint>20~600초, 기본 300초</FieldHint></label>
      <label>근거 방식
        <select disabled={!settings || pending} value={evidenceMode} onChange={e => setEvidenceMode(e.target.value === 'direct' ? 'direct' : 'grader')}>
          <option value="grader">근거 찾기 서브 에이전트</option>
          <option value="direct">메인이 직접</option>
        </select>
      </label>
      <label>서브 에이전트 동시 실행
        <select disabled={!settings || pending} value={parallelMode} onChange={e => setParallelMode(e.target.value === 'off' ? 'off' : 'auto')}>
          <option value="auto">자동(외부 모델일 때)</option>
          <option value="off">끔</option>
        </select>
        <FieldHint>Ollama로 돌 때는 켜지지 않습니다</FieldHint>
      </label>
      <label><input type="checkbox" disabled={!settings || pending} checked={autoCompact} onChange={e => setAutoCompact(e.target.checked)} />자동 압축</label>
      <label>자동 압축 시점(%)<input type="number" min={1} max={100} step={1} disabled={!settings || pending} value={compactPct} onChange={e => setCompactPct(e.target.value)} /><FieldHint>1~100%, 기본 100%. 압축 한계(문맥 길이 − 출력 최대 토큰)에 곱합니다</FieldHint></label>
      <label>동시 실행 수<input type="number" min={1} max={8} step={1} disabled={!settings || pending} value={concurrent} onChange={e => setConcurrent(e.target.value)} /><FieldHint>1~8개, 기본 3개. 질문 단계가 모두 외부 연결일 때만 여러 대화가 함께 돕니다</FieldHint></label>
      {usesCli && <p className="muted">CLI 연결은 호출마다 프로그램을 띄워 느립니다. 시간 한도를 넉넉히 두세요</p>}
      <div className="actions"><button disabled={!settings || pending} onClick={() => void saveLimits()}>실행 한도 저장</button></div>{message && <p role="status">{message}</p>}
    </section>
    <section className="card setup-form" aria-label="상세 기록">
      <Titled title="상세 기록"><p className="muted">개발자 모드의 ‘호출 상세’에서 입력과 출력을 확인합니다. {settings?.trace.source
        ? <>서버 환경 변수 <code>MAILMGR_QA_TRACE=1</code> 또는 <code>0</code>이 설정보다 우선합니다.</>
        : <>이 서버는 실행할 때 환경 변수 <code>MAILMGR_QA_TRACE=1</code>로만 켤 수 있습니다.</>}</p></Titled>
      {settings && <>
        <div className="actions"><span>상세 기록 {settings.trace.enabled ? '켜짐' : '꺼짐'}</span>
          {settings.trace.source === 'setting' && <button className="switch" role="switch" aria-label="질문 상세 기록" aria-checked={settings.trace.enabled}
            disabled={pending} onClick={() => void saveTrace()} />}
        </div>
        <p className="muted">질문·메일 본문·명령어와 실행 결과가 이 PC에 저장될 수 있습니다. 보관 기간 {settings.trace.retention_days ?? 7}일{settings.trace.max_total_mb && ` · 최대 ${settings.trace.max_total_mb}MB`}</p>
        {settings.trace.source === 'env' && <p className="muted">서버 환경 변수로 관리 중입니다.</p>}
        <p>기록 폴더: <code>{settings.trace.directory}</code></p>
        {traceMessage && <p role="status">{traceMessage}</p>}
      </>}
    </section>
  </div><Stages key={revision} revision={revision} group="agent" onCliUseChanged={setUsesCli} /></div><AnswerEvaluation /></div>
}
