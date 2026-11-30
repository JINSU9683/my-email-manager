import { useCallback, useEffect, useState } from 'react'
import { request } from './http.ts'
import { Titled } from './info.tsx'

type Question = { id?: string; question: string; answer_mail_ids: number[]; type: string; enabled?: boolean; source?: 'sample' | 'user' }
type Metric = { count: number; recall_at_10: number; mrr: number }
type Run = {
  id: number; started_at: string; recall_at_10: number; mrr: number; by_type: Record<string, Metric>
  settings: { mode: string; rewrite: boolean; rerank: boolean; source?: string | null; configuration?: { embedding?: string; reranker?: string; settings?: Record<string, unknown> } }
  timings: { count: number }
}
const TYPES: Record<string, string> = {
  body: '본문', attachment: '첨부', person: '사람', period: '기간', english: '영어',
  body_fact: '본문 사실', attachment_version: '첨부 버전', docx_fact: '워드 문서',
  html_attachment_fact: 'HTML 첨부', image_only: '이미지', merged_table: '병합 표',
  message_file: '첨부 메일', multi_hop: '여러 메일 종합', noise_distractor: '비슷한 메일 구분',
  pdf_fact: 'PDF 문서', same_attachment: '공유 첨부', table_fact: '표의 사실',
  unresolved: '미해결 사항', vehicle_code: '차량 코드', vehicle_context: '차량 문맥',
  web_link: '웹 링크', xlsx_fact: '엑셀 문서',
}
const MODES: Record<string, string> = { keyword: '키워드', vector: '의미 검색', hybrid: '하이브리드' }
const SOURCES: Record<string, string> = { user: '회사 PC 사용자 세트', sample: '샘플 세트' }
const percentage = (n: number) => `${(n * 100).toFixed(1)}%`
const date = (iso: string) => new Date(iso).toLocaleString('ko-KR')

function Summary({ run }: { run: Run }) {
  const config = run.settings.configuration
  const reranker = config?.settings?.['search.reranker_model'] ?? config?.reranker
  return <span>{SOURCES[run.settings.source ?? ''] ?? '전체 세트'} · {MODES[run.settings.mode] ?? run.settings.mode} · 질의 변환 {run.settings.rewrite ? '사용' : '생략'} · 리랭커 {run.settings.rerank ? '사용' : '생략'}
    {config?.embedding && ` · ${config.embedding}`}{typeof reranker === 'string' && ` · ${reranker}`}</span>
}

function QuestionEditor({ item, candidate = false, disabled, onSave, onDelete }: {
  item: Question; candidate?: boolean; disabled: boolean
  onSave: (question: Question) => Promise<void>; onDelete?: () => Promise<void>
}) {
  const [text, setText] = useState(item.question)
  const [answers, setAnswers] = useState(item.answer_mail_ids.join(', '))
  const [kind, setKind] = useState(item.type)
  const [enabled, setEnabled] = useState(item.enabled ?? true)
  const [error, setError] = useState('')
  const [confirmDelete, setConfirmDelete] = useState(false)
  const parsed = answers.split(/[,\s]+/).filter(Boolean).map(Number)
  const valid = !!text.trim() && parsed.length > 0 && parsed.every((id) => Number.isSafeInteger(id) && id > 0)
  const save = async () => {
    setError('')
    try { await onSave({ ...item, question: text.trim(), answer_mail_ids: [...new Set(parsed)], type: kind, enabled }) }
    catch (e) { setError(e instanceof Error ? e.message : '문항을 저장하지 못했습니다.') }
  }
  return <form className="setup-form question-editor" onSubmit={(e) => { e.preventDefault(); void save() }}>
    <fieldset disabled={disabled}><legend>{candidate ? '검수할 후보' : enabled ? '평가에 사용' : '평가에서 끔'}</legend>
      <label>질문<textarea maxLength={2000} required value={text} onChange={(e) => setText(e.target.value)} /></label>
      <label>정답 메일 번호(쉼표로 구분)<input required value={answers} onChange={(e) => setAnswers(e.target.value)} /></label>
      <p className="answer-links">정답 확인 · {parsed.filter((id) => Number.isSafeInteger(id) && id > 0).map((id) => <a key={id} href={`/mail/${id}`} target="_blank" rel="noopener noreferrer">메일 #{id} 열기</a>)}</p>
      <label>유형<select value={kind} onChange={(e) => setKind(e.target.value)}>
        {!TYPES[kind] && <option value={kind}>{kind}</option>}{Object.entries(TYPES).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      {!candidate && <label><input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />평가에 사용(끄려면 선택 해제 후 저장)</label>}
      <div className="actions"><button disabled={!valid}>{candidate ? '채택' : item.id ? '문항 저장' : '문항 추가'}</button>
        {onDelete && <button type="button" onClick={() => setConfirmDelete(!confirmDelete)}>문항 지우기</button>}</div>
      {confirmDelete && <div className="hint">이 문항을 지웁니다.<div className="actions"><button type="button" onClick={() => void onDelete?.().catch(() => setError('문항을 지우지 못했습니다.'))}>지우기 확인</button><button type="button" onClick={() => setConfirmDelete(false)}>취소</button></div></div>}
    </fieldset>
    {error && <p className="error" role="alert">{error}</p>}
  </form>
}

export function SearchQuality() {
  const [runs, setRuns] = useState<Run[] | null>(null)
  const [questions, setQuestions] = useState<Question[]>([])
  const [candidates, setCandidates] = useState<Question[]>([])
  const [source, setSource] = useState('user')
  const [mode, setMode] = useState('hybrid')
  const [rewrite, setRewrite] = useState(true)
  const [reranker, setReranker] = useState<string | null>(null)
  const [rerankers, setRerankers] = useState<string[]>([])
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [manualVersion, setManualVersion] = useState(0)
  const refresh = useCallback(async () => {
    const [history, set, config] = await Promise.all([
      request<{ items: Run[] }>('/search/evaluation/recent'),
      request<{ items: Question[] }>('/search/evaluation/questions'),
      request<{ reranker: string | null; reranker_choices: string[] }>('/search/settings'),
    ])
    setRuns(history.items); setQuestions(set.items); setReranker(config.reranker); setRerankers(config.reranker_choices)
  }, [])
  useEffect(() => {
    void Promise.resolve().then(refresh).catch(() => setError('검색 품질 정보를 불러오지 못했습니다.'))
  }, [refresh])
  const action = async (label: string, work: () => Promise<void>) => {
    setBusy(label); setError(''); setMessage('')
    try { await work(); await refresh() }
    catch (e) { setError(e instanceof Error ? e.message : '처리하지 못했습니다.'); throw e }
    finally { setBusy('') }
  }
  const save = async (item: Question) => {
    await action('문항 저장 중…', async () => {
      await request(`/search/evaluation/questions${item.id ? `/${encodeURIComponent(item.id)}` : ''}`, {
        question: item.question, answer_mail_ids: item.answer_mail_ids, type: item.type, enabled: item.enabled ?? true,
      })
      setMessage('평가 문항을 저장했습니다.')
    })
    if (!item.id) setSource('user')
  }
  const selected = questions.filter((q) => q.source === source)
  const latest = runs?.[0]
  return <section className="search-quality" aria-busy={!!busy}>
    <Titled title="검색 품질"><p className="muted">회사 PC의 질문은 이 PC 안에서 만들고 검수합니다. 샘플 점수는 검색 설정 비교용입니다.</p></Titled>
    <section className="card">
      <h4>마지막 평가</h4>
      {runs === null ? <p>평가 기록을 불러오는 중…</p> : latest ? <>
        <p>{date(latest.started_at)} · {latest.timings.count}문항</p><p className="muted"><Summary run={latest} /></p>
        <div className="quality-metrics"><p>Recall@10 <strong>{percentage(latest.recall_at_10)}</strong></p><p>MRR <strong>{latest.mrr.toFixed(3)}</strong></p><p>출처 정확도 <strong>P2 이후</strong></p></div>
        <div className="table-scroll"><table className="list"><caption>유형별 검색 품질</caption><thead><tr><th>유형</th><th>문항 수</th><th>Recall@10</th><th>MRR</th></tr></thead><tbody>{Object.entries(latest.by_type).map(([kind, metric]) => <tr key={kind}><td>{TYPES[kind] ?? kind}</td><td>{metric.count}</td><td>{percentage(metric.recall_at_10)}</td><td>{metric.mrr.toFixed(3)}</td></tr>)}</tbody></table></div>
      </> : <p>아직 평가 기록이 없습니다. 검수한 문항을 추가한 다음 평가하세요.</p>}
    </section>
    <section className="card setup-form"><h4>평가 실행</h4>
      <fieldset disabled={!!busy}><legend>평가 설정</legend>
        <label>평가 세트<select value={source} onChange={(e) => setSource(e.target.value)}>{Object.entries(SOURCES).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</select></label>
        <label>검색 방식<select value={mode} onChange={(e) => setMode(e.target.value)}>{Object.entries(MODES).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</select></label>
        <label><input type="checkbox" checked={rewrite} onChange={(e) => setRewrite(e.target.checked)} />질의 변환 사용</label>
        <label>리랭커(검색에도 적용)<select value={reranker ?? ''} onChange={(e) => { const value = e.target.value || null; void action('리랭커 설정 저장 중…', async () => { await request('/search/settings', { reranker: value }); setMessage(value ? '리랭커를 켰습니다. 처음 검색할 때 모델을 올립니다.' : '리랭커를 껐습니다.') }).catch(() => {}) }}><option value="">끔(기본)</option>{rerankers.map((name) => <option key={name} value={name}>{name}</option>)}</select></label>
        <p>{SOURCES[source]} · 켜진 문항 {selected.filter((q) => q.enabled).length}개{source === 'user' && ' / 목표 20개'}</p>
        <div className="actions"><button disabled={!selected.some((q) => q.enabled)} onClick={() => void action('평가 중… 문항 수에 따라 몇 분 걸릴 수 있습니다.', async () => { await request('/search/evaluation/run', { source, mode, rewrite, rerank: reranker !== null }); setMessage('평가를 마쳤습니다.') }).catch(() => {})}>지금 평가</button></div>
      </fieldset>
    </section>
    {busy && <p role="status">{busy}</p>}{message && <p role="status">{message}</p>}{error && <p className="error" role="alert">{error}</p>}
    <section className="card"><h4>회사 PC 평가 세트 만들기</h4>
      <p>최근 등재 메일 최대 20통에서 로컬 LLM이 질문 후보를 만듭니다. 단순 알림 질문은 제외하고, 정답 메일을 열어 확인한 뒤 채택하세요.</p>
      <div className="actions"><button disabled={!!busy} onClick={() => void action('질문 후보 만드는 중…', async () => { const result = await request<{ items: Question[] }>('/search/evaluation/candidates', { count: 20 }); setCandidates(result.items); setMessage(result.items.length ? `후보 ${result.items.length}개를 검수해 주세요.` : '적합한 질문 후보가 없습니다. 직접 문항을 추가할 수 있습니다.') }).catch(() => {})}>질문 후보 만들기</button></div>
      {candidates.map((item, i) => <details key={`${item.answer_mail_ids.join(',')}-${item.question}`} open><summary>후보 {i + 1} · {item.question}</summary><QuestionEditor item={item} candidate disabled={!!busy} onSave={async (edited) => { await save(edited); setCandidates((items) => items.filter((q) => q !== item)) }} /><div className="actions"><button disabled={!!busy} onClick={() => setCandidates(candidates.filter((q) => q !== item))}>후보 버리기</button></div></details>)}
      <details><summary>문항 직접 추가</summary><QuestionEditor key={manualVersion} item={{ question: '', answer_mail_ids: [], type: 'body' }} disabled={!!busy} onSave={async (item) => { await save(item); setManualVersion((version) => version + 1) }} /></details>
    </section>
    <section className="card"><h4>{SOURCES[source]} 문항 {selected.length}개</h4>
      {!selected.length && <p className="muted">이 세트에 문항이 없습니다.{source === 'sample' ? '샘플 평가 세트를 먼저 불러와야 합니다.' : '후보를 채택하거나 문항을 직접 추가하세요.'}</p>}
      {selected.map((item) => <details key={`${item.id}-${item.question}-${item.enabled}-${item.answer_mail_ids.join(',')}`}><summary>{item.enabled ? '사용' : '끔'} · {item.question}</summary><QuestionEditor item={item} disabled={!!busy} onSave={save} onDelete={() => action('문항 지우는 중…', async () => { await request(`/search/evaluation/questions/${encodeURIComponent(item.id!)}/delete`, {}); setMessage('문항을 지웠습니다.') })} /></details>)}
    </section>
    <section className="card"><h4>최근 실행 이력</h4><div className="table-scroll"><table className="list"><thead><tr><th>실행 시각</th><th>설정</th><th>Recall@10</th><th>MRR</th></tr></thead><tbody>{runs?.map((run) => <tr key={run.id}><td>{date(run.started_at)}</td><td><Summary run={run} /></td><td>{percentage(run.recall_at_10)}</td><td>{run.mrr.toFixed(3)}</td></tr>)}</tbody></table></div>{runs?.length === 0 && <p className="muted">최근 실행 이력이 없습니다.</p>}</section>
  </section>
}
