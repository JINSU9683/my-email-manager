import { useEffect, useRef, useState } from 'react'
import { request } from './http.ts'
import { Stages, type Endpoint, type ModelItem } from './llm-settings.tsx'

type EvidenceMode = 'grader' | 'direct'
type Settings = { limits: { max_calls: number; time_limit_s: number; evidence_mode: EvidenceMode }; trace: { enabled: boolean; directory: string }; running_turn_id: number | null }
type Metrics = { questions: number; citation_accuracy: number | null; unknown_rate: number | null; answer_accuracy: number | null; judged_accuracy?: number | null; judge_failed?: number; judge_backup?: number; unknown_accuracy: number | null; avg_seconds: number; max_seconds: number; avg_calls: number; max_calls: number; unsourced_units: number; research_over_two: number; failed: number }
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
  return <section className="card setup-form" aria-label="답변 평가"><h3>답변 평가</h3>
    <p>검색 품질 평가의 문항으로 수동 평가합니다. 평가 중에는 질문을 실행할 수 없습니다.</p>
    <div className="actions"><button disabled={!state || active || pending} onClick={() => void run(false)}>평가 실행</button><button disabled={!active || pending} onClick={() => void run(true)}>평가 중지</button></div>
    {state && <p role="status">{STATUS_LABELS[state.status]}{state.status !== 'idle' && ` · ${state.done} / ${state.total}문항`}</p>}
    {active && <progress aria-label="답변 평가 진행" value={state?.done ?? 0} max={Math.max(state?.total ?? 0, 1)} />}
    {state?.status === 'failed' && <p role="alert">답변 평가를 완료하지 못했습니다. 연결과 모델 설정을 확인한 뒤 다시 실행하세요.</p>}
    {message && <p role="alert">{message}</p>}
    {pollError && <p role="alert">{pollError}</p>}
    {last && <div className="agent-eval-result"><h4>마지막 결과</h4><p className="muted">{new Date(last.finished_at).toLocaleString('ko-KR')} · {last.questions}문항</p>
      <dl className="agent-metrics"><dt>출처 정확도</dt><dd>{percent(last.citation_accuracy)}</dd><dt>모름 비율</dt><dd>{percent(last.unknown_rate)}</dd><dt>평균 시간</dt><dd>{last.avg_seconds.toFixed(1)}초</dd><dt>최대 시간</dt><dd>{last.max_seconds.toFixed(1)}초</dd><dt>답변 정확</dt><dd>{percent(last.answer_accuracy)}</dd><dt>판정 정확</dt><dd>{percent(last.judged_accuracy ?? null)}{last.judge_failed ? ` · 판정 실패 ${last.judge_failed}건` : ''}{last.judge_backup ? ` · 대체 채점 ${last.judge_backup}문항` : ''}</dd><dt>모름 정확</dt><dd>{percent(last.unknown_accuracy)}</dd><dt>평균 모델 호출</dt><dd>{last.avg_calls.toFixed(1)}회</dd><dt>최대 모델 호출</dt><dd>{last.max_calls}회</dd><dt>출처 없는 사실 단위</dt><dd>{last.unsourced_units}건</dd><dt>다시 검색 2회 초과</dt><dd>{last.research_over_two}문항</dd><dt>실패</dt><dd>{last.failed}문항</dd></dl>
      <h4>유형별 결과</h4><div className="agent-table-scroll"><table><thead><tr><th>유형</th><th>문항 수</th><th>출처 정확도</th><th>모름 비율</th><th>답변 정확</th><th>판정 정확</th><th>모름 정확</th><th>평균 시간</th><th>실패</th></tr></thead><tbody>{Object.entries(last.by_type).map(([kind, row]) => <tr key={kind}><th scope="row">{TYPE_LABELS[kind] ?? kind}</th><td>{row.questions}</td><td>{percent(row.citation_accuracy)}</td><td>{percent(row.unknown_rate)}</td><td>{percent(row.answer_accuracy)}</td><td>{percent(row.judged_accuracy ?? null)}</td><td>{percent(row.unknown_accuracy)}</td><td>{row.avg_seconds.toFixed(1)}초</td><td>{row.failed}</td></tr>)}</tbody></table></div>
      <p className="muted">출처 정확도는 정답 메일이 있는 문항, 답변 정확은 정답 문자열이 있는 문항, 모름 정확은 근거 없는 문항을 대상으로 계산합니다.</p>
    </div>}
  </section>
}

function BulkStages({ onChanged }: { onChanged: () => void }) {
  const [models, setModels] = useState<ModelItem[]>([])
  const [endpoints, setEndpoints] = useState<Endpoint[]>([])
  const [endpoint, setEndpoint] = useState('')
  const [model, setModel] = useState('')
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  useEffect(() => {
    let cancelled = false
    void Promise.all([request<{ items: ModelItem[] }>('/llm/models'), request<{ items: Endpoint[] }>('/llm/endpoints')])
      .then(([list, eps]) => { if (!cancelled) { setModels(list.items); setEndpoints(eps.items); const first = list.items[0]; setEndpoint(first?.endpoint ?? eps.items[0]?.name ?? ''); setModel(first?.model ?? '') } })
      .catch(e => { if (!cancelled) setMessage(errorText(e)) })
    return () => { cancelled = true }
  }, [])
  const apply = async () => {
    setPending(true); setMessage('')
    try { await request('/qa/settings/stages', { endpoint, model }, undefined, 'PUT'); onChanged(); setMessage('일곱 단계의 연결과 모델을 바꿨습니다.') }
    catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  return <section className="card setup-form" aria-label="한꺼번에 바꾸기"><h3>한꺼번에 바꾸기</h3><p>일곱 단계의 연결과 모델을 한 번에 바꿉니다. 다음 질문부터 쓰입니다.</p>
    <label>한꺼번에 바꿀 연결<select disabled={pending} value={endpoint} onChange={e => { setEndpoint(e.target.value); setModel(models.find(m => m.endpoint === e.target.value)?.model ?? '') }}>{endpoints.map(ep => <option key={ep.name} value={ep.name}>{ep.name}</option>)}</select></label>
    <label>한꺼번에 바꿀 모델<select disabled={pending} value={model} onChange={e => setModel(e.target.value)}>{!model && <option value="">모델을 고르세요</option>}{models.filter(m => m.endpoint === endpoint).map(m => <option key={m.id} value={m.model}>{m.model}</option>)}</select></label>
    <p className="muted">연결과 모델은 LLM 단계 탭에서 등록하고 시험할 수 있습니다.</p>
    <div className="actions"><button disabled={pending || !endpoint || !model} onClick={() => void apply()}>일곱 단계에 적용</button></div>
    {message && <p role="status">{message}</p>}
  </section>
}

export function AgentSettings() {
  const [settings, setSettings] = useState<Settings | null>(null)
  const [calls, setCalls] = useState('8')
  const [seconds, setSeconds] = useState('90')
  const [evidenceMode, setEvidenceMode] = useState<EvidenceMode>('grader')
  const [revision, setRevision] = useState(0)
  const [usesCli, setUsesCli] = useState(false)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  useEffect(() => {
    let cancelled = false
    void request<Settings>('/qa/settings').then(value => { if (!cancelled) { setSettings(value); setCalls(String(value.limits.max_calls)); setSeconds(String(value.limits.time_limit_s)); setEvidenceMode(value.limits.evidence_mode) } }).catch(e => { if (!cancelled) setMessage(errorText(e)) })
    return () => { cancelled = true }
  }, [])
  const saveLimits = async () => {
    setPending(true); setMessage('')
    try { setSettings(await request<Settings>('/qa/settings/limits', { max_calls: calls.trim() ? Number(calls) : null, time_limit_s: seconds.trim() ? Number(seconds) : null, evidence_mode: evidenceMode }, undefined, 'PUT')); setMessage('실행 한도를 저장했습니다.') }
    catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  return <div className="agent-settings"><h2>에이전트</h2><div className="agent-settings-grid"><div className="llm-settings-column"><BulkStages onChanged={() => setRevision(r => r + 1)} />
    <section className="card setup-form" aria-label="실행 한도"><h3>실행 한도</h3>
      <label>메인 에이전트 호출 상한<input type="number" min={2} max={20} step={1} disabled={!settings || pending} value={calls} onChange={e => setCalls(e.target.value)} /><span className="muted">2~20회, 기본 8회</span></label>
      <label>시간 상한(초)<input type="number" min={20} max={600} step={1} disabled={!settings || pending} value={seconds} onChange={e => setSeconds(e.target.value)} /><span className="muted">20~600초, 기본 180초</span></label>
      <label>근거 방식
        <select disabled={!settings || pending} value={evidenceMode} onChange={e => setEvidenceMode(e.target.value === 'direct' ? 'direct' : 'grader')}>
          <option value="grader">근거 찾기 서브 에이전트</option>
          <option value="direct">메인이 직접</option>
        </select>
      </label>
      {usesCli && <p className="muted">CLI 연결은 호출마다 프로그램을 띄워 느립니다. 시간 한도를 넉넉히 두세요</p>}
      <div className="actions"><button disabled={!settings || pending} onClick={() => void saveLimits()}>실행 한도 저장</button></div>{message && <p role="status">{message}</p>}
    </section>
    <section className="card setup-form" aria-label="상세 기록"><h3>상세 기록</h3>{settings && <><p>상세 기록 {settings.trace.enabled ? '켜짐' : '꺼짐'}</p><p>기록 폴더: <code>{settings.trace.directory}</code></p></>}<p className="muted">서버를 실행할 때 환경 변수 <code>MAILMGR_QA_TRACE=1</code>로만 켤 수 있습니다. 기록에는 질문·응답·메일 내용이 포함될 수 있으며 7일 뒤 자동 삭제됩니다.</p></section>
  </div><Stages key={revision} revision={revision} group="agent" onCliUseChanged={setUsesCli} /></div><AnswerEvaluation /></div>
}
