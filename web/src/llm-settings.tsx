import { useEffect, useRef, useState } from 'react'
import { cachedRequest, request } from './http.ts'
import { usePoll } from './hooks/use-poll.ts'
import { REQUIRED_OLLAMA_MODELS } from './lib/ollama.ts'
import { FieldHint, Titled } from './info.tsx'
import { useHint } from './hint.tsx'

export type Endpoint = { name: string; kind: string; base_url: string; rpm: number | null; has_key: boolean; test_supported: boolean }
type Stage = { group: 'agent' | 'general'; tool_mode: 'native' | 'json'; prompt_path: string; is_default: boolean; stage: string; endpoint: string; model: string; effort: string | null; thinking: boolean | null; thinking_budget: number | null; system_prompt: string | null; retry_prompt: string | null; prompt_version: string; max_tokens: number; num_ctx: number }
type History = { id: string; created_at: string; version: string; is_default: boolean; content: string }
export type ModelItem = { id: number; endpoint: string; model: string; used_by: string[] }
const LABELS: Record<string, string> = { triage: '등재 판정', image_text: '이미지 텍스트화', image_summary: '이미지 요약', attachment_description: '첨부 설명', mail_interpretation: '메일 요약', thread_card: '스레드 카드', thread_card_issues: '스레드 카드(이슈)', thread_card_detail: '스레드 카드 상세', signature_fields: '서명 정리', person_card: '인물 카드', query_rewrite: '질의 변환', eval_question: '평가 질문', qa_eval_judge: '답변 판정', qa_eval_judge_external: '답변 판정(외부)', qa_eval_judge_backup: '답변 판정(대체)', qa_image: '이미지에 묻기', qa_main: '메인 에이전트', qa_semantic_search: '근거 찾기', qa_explore: '읽기·탐색', qa_verify: '근거 확인', qa_inquiry: '문의 판정', qa_compact: '대화 요약', qa_coverage: '답 점검', qa_route: '질문 분류' }
const errorText = (e: unknown) => e instanceof Error ? e.message : String(e)
const AGENT_ORDER = ['qa_main', 'qa_semantic_search', 'qa_explore', 'qa_verify', 'qa_inquiry', 'qa_compact', 'qa_coverage', 'qa_route', 'thread_card_issues']
const isCliKind = (kind: string | undefined) => kind === 'codex_exec' || kind === 'claude_cli'

function useConnectionTrial() {
  const stop = useRef(false)
  const trial = useRef('')
  const [activeTest, setActiveTest] = useState<string | null>(null)
  const [waitSeconds, setWaitSeconds] = useState<number | null>(null)
  usePoll(
    async (signal) => {
      if (!activeTest) return
      try {
        const value = await request<{ wait_seconds: number | null }>(`/llm/tests/${activeTest}`, undefined, signal)
        if (!signal.aborted) setWaitSeconds(value.wait_seconds)
      } catch {
        // 일시적 폴링 오류는 무시한다.
      }
    },
    { enabled: Boolean(activeTest), intervalMs: 500, resetKey: activeTest },
  )
  useEffect(() => {
    if (!activeTest) return
    return () => {
      void request(`/llm/tests/${activeTest}`, undefined, undefined, 'DELETE').catch(() => {})
    }
  }, [activeTest])
  const beginTest = () => { stop.current = false; trial.current = crypto.randomUUID(); setActiveTest(trial.current); setWaitSeconds(null) }
  const finishTest = () => { setActiveTest(null); setWaitSeconds(null) }
  const stopTest = async () => { stop.current = true; await request(`/llm/tests/${trial.current}`, undefined, undefined, 'DELETE') }
  return { stop, trial, activeTest, waitSeconds, beginTest, finishTest, stopTest }
}

// 쓸 모델을 "연결 / 모델" 항목으로 목록에 추가해 두고, 단계에서는 이 목록에서 고른다.
function ModelList({ revision, onChanged }: { revision: number; onChanged: () => void }) {
  const { trial, activeTest, waitSeconds, beginTest, finishTest, stopTest } = useConnectionTrial()
  const [items, setItems] = useState<ModelItem[]>([])
  const [endpoints, setEndpoints] = useState<Endpoint[]>([])
  const [endpoint, setEndpoint] = useState('')
  const [model, setModel] = useState('')
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  useEffect(() => {
    let cancelled = false
    void Promise.all([cachedRequest<{ items: ModelItem[] }>('/llm/models'), request<{ items: Endpoint[] }>('/llm/endpoints')])
      .then(([models, eps]) => { if (!cancelled) { setItems(models.items); setEndpoints(eps.items); setEndpoint(current => eps.items.some(ep => ep.name === current) ? current : eps.items[0]?.name ?? '') } })
      .catch(e => { if (!cancelled) setMessage(errorText(e)) })
    return () => { cancelled = true }
  }, [revision])
  const run = async (action: () => Promise<string>) => {
    setPending(true); setMessage('')
    try { setMessage(await action()) } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  const add = () => run(async () => { await request('/llm/models', { endpoint, model }); setModel(''); onChanged(); return '모델을 목록에 추가했습니다. 단계에서 고를 수 있습니다.' })
  const remove = (item: ModelItem) => run(async () => { await request(`/llm/models/${item.id}`, undefined, undefined, 'DELETE'); onChanged(); return '목록에서 지웠습니다.' })
  const test = (item: ModelItem) => run(async () => {
    beginTest()
    setMessage('연결 시험 중…')
    try {
      const result = await request<{ ok: boolean; seconds: number; detail: string }>(`/llm/endpoints/${encodeURIComponent(item.endpoint)}/test`, { model: item.model, test_id: trial.current })
      return `${item.endpoint} / ${item.model}: ${result.ok ? '성공' : '실패'} · ${result.detail} (${result.seconds}초)`
    } finally { finishTest() }
  })
  return <section className="card setup-form" aria-label="모델 목록"><Titled title="모델 목록"><p className="muted">쓸 모델을 연결과 함께 추가해 두면 모든 단계에서 골라 쓸 수 있습니다. 단계가 쓰는 모델은 지울 수 없습니다.</p></Titled>
    {items.map(item => <div className="endpoint" key={item.id}><div><strong>{item.endpoint} / {item.model}</strong><p className="muted">{item.used_by.length ? `사용: ${item.used_by.map(s => LABELS[s] ?? s).join(', ')}` : '쓰는 단계 없음'}</p></div>
      <div className="actions"><button disabled={pending} onClick={() => void test(item)} aria-label={`${item.endpoint} / ${item.model} 연결 시험`}>연결 시험</button><button disabled={pending || item.used_by.length > 0} onClick={() => void remove(item)} aria-label={`${item.endpoint} / ${item.model} 삭제`}>삭제</button></div></div>)}
    <h4>모델 추가</h4>
    <label>추가할 모델의 연결<select value={endpoint} onChange={e => setEndpoint(e.target.value)}>{endpoints.map(ep => <option key={ep.name} value={ep.name}>{ep.name}</option>)}</select></label>
    <label>추가할 모델 이름<input value={model} onChange={e => setModel(e.target.value)} placeholder="예: gemma4:e4b" /></label>
    <div className="actions"><button disabled={pending || !endpoint || !model.trim()} onClick={() => void add()}>모델 추가</button></div>
    {activeTest && <button onClick={() => void stopTest().catch(e => setMessage(errorText(e)))}>모델 시험 중지</button>}
    {activeTest && waitSeconds !== null && <p role="status">요청 한도 대기 {waitSeconds}초</p>}
    {message && <p role="status">{message}</p>}
  </section>
}

type Discover = { ok: boolean; seconds: number; detail: string; models: string[]; listing_supported: boolean }
type TestRow = { model: string; state: 'waiting' | 'testing' | 'ok' | 'fail' | 'stopped' | 'skipped'; detail?: string; seconds?: number }
// 연결이 반환한 모델이 이보다 많으면 시험할 모델을 고르게 한다.
const PICK_ABOVE = 5
// 서버 env.py REQUIRED_MODELS와 같다. 초기 구축 마법사가 먼저 시험한다.
const ROW_STATE: Record<TestRow['state'], string> = { waiting: '대기', testing: '시험 중…', ok: '성공', fail: '실패', stopped: '중지함', skipped: '시험 안 함' }

// 연결 시험: 모델 없이 접속을 확인해 모델 목록을 받고, 모델마다 시험한 뒤 성공한 모델을 저장한다.
export function Connections({ onTested, onSaved }: { onTested?: (ok: boolean) => void; onSaved?: () => void }) {
  const [items, setItems] = useState<Endpoint[]>([])
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [kind, setKind] = useState('openai')
  const [key, setKey] = useState('')
  const [rpm, setRpm] = useState('')
  const [manual, setManual] = useState('')
  const [target, setTarget] = useState<string | null>(null) // 결과가 저장된 연결의 것이면 그 이름
  const [tested, setTested] = useState(false)
  const [rows, setRows] = useState<TestRow[]>([])
  const [listingSupported, setListingSupported] = useState(true)
  const [picking, setPicking] = useState(false) // 모델이 많아 시험할 모델을 고르는 중
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [filter, setFilter] = useState('') // 모델이 많을 때 이름으로 거르기
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const { stop, trial, activeTest, waitSeconds, beginTest, finishTest, stopTest } = useConnectionTrial()
  const refresh = async () => setItems((await request<{ items: Endpoint[] }>('/llm/endpoints')).items)
  useEffect(() => { void request<{ items: Endpoint[] }>('/llm/endpoints').then(data => setItems(data.items)).catch(e => setMessage(errorText(e))) }, [])
  const clearResults = () => { setRows([]); setTarget(null); setTested(false); setListingSupported(true); setPicking(false); setPicked(new Set()); setFilter('') }
  const clearForm = () => { setName(''); setUrl(''); setKind('openai'); setKey(''); setRpm('') }
  const edit = async (item: Endpoint) => {
    setPending(true); setMessage('')
    try {
      const result = await request<{ api_key: string | null }>(`/llm/endpoints/${encodeURIComponent(item.name)}/key`)
      setName(item.name); setUrl(item.base_url); setKind(item.kind); setKey(result.api_key ?? ''); setRpm(item.rpm == null ? '' : String(item.rpm)); clearResults()
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  const payload = () => ({ name, base_url: url, kind, rpm: rpm.trim() ? (Number.isFinite(Number(rpm)) ? Number(rpm) : rpm) : null, ...(key ? { api_key: key } : {}) })
  const testOne = async (model: string, saved: string | null): Promise<TestRow> => {
    try {
      const result = await request<{ ok: boolean; seconds: number; detail: string }>(saved ? `/llm/endpoints/${encodeURIComponent(saved)}/test` : '/llm/endpoints/test', saved ? { model, test_id: trial.current } : { ...payload(), model, test_id: trial.current })
      if (stop.current) return { model, state: 'stopped' }
      return { model, state: result.ok ? 'ok' : 'fail', detail: result.detail, seconds: result.seconds }
    } catch (e) { return { model, state: 'fail', detail: errorText(e) } }
  }
  // 모델을 차례로 하나씩 시험한다(로컬 GPU·사내 호출 한도를 넘지 않게).
  // 로컬 Ollama는 앱에 필요한 모델을 먼저 시험하고, 모두 성공하면 나머지를 기다리지 않고 다음 단계를 연다
  // (2026-11-26 파일럿 e2e: 설치된 9개를 다 시험하느라 약 2분, 큰 모델이 llama-server를 멈춤).
  // base를 주면 그 줄들은 남기고 고른 모델만 다시 시험한다(모델 고르기).
  const testAll = async (models: string[], saved: string | null, base: TestRow[] = []) => {
    const required = saved === 'ollama' ? REQUIRED_OLLAMA_MODELS.filter(m => models.includes(m)) : []
    const ordered = [...required, ...models.filter(m => !required.includes(m))]
    let current: TestRow[] = base.length ? base.map(r => ordered.includes(r.model) ? { model: r.model, state: 'waiting' } : r) : ordered.map(model => ({ model, state: 'waiting' }))
    setRows(current)
    let anyOk = false
    let opened = false
    for (const model of ordered) {
      if (stop.current) break
      current = current.map(r => r.model === model ? { ...r, state: 'testing' } : r); setRows(current)
      const done = await testOne(model, saved)
      anyOk ||= done.state === 'ok'
      current = current.map(r => r.model === model ? done : r); setRows(current)
      if (!opened && required.length === REQUIRED_OLLAMA_MODELS.length && required.every(m => current.some(r => r.model === m && r.state === 'ok'))) {
        opened = true
        onTested?.(true)
      }
    }
    if (stop.current) { current = current.map(r => r.state === 'waiting' ? { ...r, state: 'stopped' } : r); setRows(current) }
    if (saved === 'ollama' && anyOk) onTested?.(true)
    return current
  }
  const discover = async (saved?: Endpoint) => {
    setPending(true); beginTest(); clearResults(); setMessage('연결 확인 중…')
    const prefix = saved ? `${saved.name}: ` : ''
    try {
      const found = await request<Discover>(saved ? `/llm/endpoints/${encodeURIComponent(saved.name)}/discover` : '/llm/endpoints/discover', saved ? { test_id: trial.current } : { ...payload(), test_id: trial.current })
      setMessage(`${prefix}${found.ok ? '' : '연결 실패 · '}${found.detail} (${found.seconds}초)`)
      if (!found.ok || stop.current) return
      setTarget(saved?.name ?? null); setTested(true); setListingSupported(found.listing_supported)
      if (found.models.length > PICK_ABOVE) {
        // 미리 고르기: 로컬 Ollama는 앱에 필요한 모델, 다른 연결은 이미 모델 목록에 있는 그 연결의 모델.
        const owner = saved?.name ?? name
        const listed = owner === 'ollama' ? REQUIRED_OLLAMA_MODELS : (await request<{ items: ModelItem[] }>('/llm/models')).items.filter(m => m.endpoint === owner).map(m => m.model)
        setRows(found.models.map(model => ({ model, state: 'skipped' }))); setPicked(new Set(found.models.filter(m => listed.includes(m)))); setPicking(true)
        setMessage(`${prefix}연결 성공 · 모델 ${found.models.length}개. 시험할 모델을 고르세요.`)
        return
      }
      const done = await testAll(found.models, saved?.name ?? null)
      const ok = done.filter(r => r.state === 'ok').length
      if (found.models.length) setMessage(`${prefix}연결 성공 · 모델 ${found.models.length}개 중 ${ok}개 시험 성공${stop.current ? ' (중지함)' : ''}`)
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false); finishTest() }
  }
  const testPicked = async () => {
    const models = rows.map(r => r.model).filter(m => picked.has(m))
    setPending(true); beginTest(); setMessage('고른 모델 시험 중…')
    try {
      const done = await testAll(models, target, rows)
      const ok = done.filter(r => r.state === 'ok').length
      setMessage(`${target ? `${target}: ` : ''}연결 성공 · 모델 ${done.length}개 중 ${ok}개 시험 성공${stop.current ? ' (중지함)' : ''}`)
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false); finishTest() }
  }
  const togglePick = (model: string, on: boolean) => setPicked(prev => { const next = new Set(prev); if (on) next.add(model); else next.delete(model); return next })
  const testManual = async () => {
    const model = manual.trim()
    setPending(true); beginTest()
    try {
      setRows(r => [...r.filter(x => x.model !== model), { model, state: 'testing' }])
      const done = await testOne(model, target)
      setRows(r => r.map(x => x.model === model ? done : x)); setManual('')
      if (target === 'ollama' && done.state === 'ok') onTested?.(true)
    } finally { setPending(false); finishTest() }
  }
  const okModels = rows.filter(r => r.state === 'ok').map(r => r.model)
  const save = async () => {
    setPending(true); setMessage('')
    // 저장한 연결을 시험한 결과도 같은 이름으로 저장하면 함께 넣는다(2026-11-26 e2e: 안내대로 "연결 저장"을
    // 누르면 결과가 지워지고 모델이 0개 저장됐다).
    const models = target === null || target === name.trim() ? okModels : []
    try {
      await request('/llm/endpoints', { ...payload(), models })
      await refresh(); onSaved?.(); if (name === 'ollama') onTested?.(false)
      setMessage(models.length ? `연결과 시험에 성공한 모델 ${models.length}개를 저장했습니다. 단계에서 고를 수 있습니다.` : '연결을 저장했습니다. 연결 시험으로 모델을 추가할 수 있습니다.')
      clearResults(); clearForm()
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  const saveModels = async () => {
    if (!target) return
    setPending(true)
    try {
      for (const model of okModels) await request('/llm/models', { endpoint: target, model })
      onSaved?.(); setMessage(`${target}: 시험에 성공한 모델 ${okModels.length}개를 모델 목록에 저장했습니다.`); clearResults()
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  const remove = async (item: Endpoint) => {
    setPending(true); setMessage('')
    try { await request(`/llm/endpoints/${encodeURIComponent(item.name)}`, undefined, undefined, 'DELETE'); await refresh(); onSaved?.(); clearResults(); setMessage(`${item.name} 연결을 지웠습니다.`) }
    catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  const results = <>
    {message && <p role="status">{message}</p>}
    {picking && <div className="actions"><button disabled={pending} onClick={() => setPicked(new Set(rows.map(r => r.model)))}>모두 선택</button><button disabled={pending} onClick={() => setPicked(new Set())}>선택 해제</button><button disabled={pending || picked.size === 0} onClick={() => void testPicked()}>선택한 모델 시험({picked.size}개)</button></div>}
    {rows.length > PICK_ABOVE && <label>모델 이름으로 거르기<input value={filter} onChange={e => setFilter(e.target.value)} placeholder="예: nemotron" /></label>}
    {rows.length > 0 && <ul className="model-tests" aria-label="모델별 시험 결과">{rows.filter(r => !filter.trim() || r.model.toLowerCase().includes(filter.trim().toLowerCase()) || picked.has(r.model)).map(r => <li key={r.model} className={r.state}>{picking ? <label style={{ display: 'inline' }}><input type="checkbox" disabled={pending} checked={picked.has(r.model)} onChange={e => togglePick(r.model, e.target.checked)} /><strong>{r.model}</strong></label> : <strong>{r.model}</strong>} · {ROW_STATE[r.state]}{r.seconds !== undefined ? ` (${r.seconds}초)` : ''}{r.state === 'fail' && r.detail ? ` · ${r.detail.slice(0, 160)}` : ''}</li>)}</ul>}
    {tested && <div className="actions"><label>모델 이름 직접 시험<input value={manual} onChange={e => setManual(e.target.value)} placeholder={listingSupported ? '목록에 없는 모델 이름' : '모델 이름'} /></label><button disabled={pending || !manual.trim()} onClick={() => void testManual()}>모델 시험</button></div>}
    {target !== null && okModels.length > 0 && <div className="actions"><button disabled={pending} onClick={() => void saveModels()}>시험에 성공한 모델 {okModels.length}개를 목록에 저장</button></div>}
  </>
  // 마법사에서는 필수인 로컬 Ollama를 맨 위에 두고 나머지는 접는다(가져오기 초기화 설계 3절 "실사용 점검 뒤 고침").
  const wizard = !!onTested
  const keyHint = useHint(<>{kind === 'gemini' && <>Google AI Studio에서 발급한 API 키를 입력하세요. 주소는 모델 목록 조회에만 쓰고, 대화는 Google 공식 API로 보냅니다. </>}이 PC의 화면에는 저장된 키가 그대로 보입니다. Windows 자격 증명 관리자에 저장하며 빈 칸이면 기존 키를 유지합니다.</>,
    { inLabel: true, original: () => <>{kind === 'gemini' && <p className="muted">Google AI Studio에서 발급한 API 키를 입력하세요. 주소는 모델 목록 조회에만 쓰고, 대화는 Google 공식 API로 보냅니다.</p>}<p className="muted">이 PC의 화면에는 저장된 키가 그대로 보입니다. Windows 자격 증명 관리자에 저장하며 빈 칸이면 기존 키를 유지합니다.</p></> })
  const testHint = useHint(`연결 시험은 모델 없이 접속을 확인하고, 연결이 주는 모델을 하나씩 시험합니다. 모델이 ${PICK_ABOVE}개보다 많으면 시험할 모델을 골라 시험합니다. 시험에 성공한 모델은 연결 저장이나 "목록에 저장"으로 모델 목록에 들어갑니다.`)
  const [optionalOpen, setOptionalOpen] = useState(false)
  const row = (item: Endpoint) => <div className="endpoint" key={item.name}><div><strong>{item.name}</strong>{wizard && item.name === 'ollama' && ' (필수)'} · {item.kind === 'codex_exec' ? 'Codex CLI' : item.kind === 'claude_cli' ? 'Claude Code CLI' : item.kind === 'gemini' ? 'Gemini API' : item.kind === 'anthropic' ? 'Claude 방식' : 'OpenAI 호환'} · {item.base_url} · {item.rpm == null ? '요청 한도 없음' : `분당 ${item.rpm}회`}</div>
      <div className="actions"><button disabled={pending} onClick={() => { setOptionalOpen(true); void edit(item) }} aria-label={`${item.name} 수정`}>수정</button><button disabled={pending} onClick={() => void discover(item)} aria-label={`${item.name} 연결 시험`}>연결 시험</button>{item.name !== 'ollama' && <button disabled={pending} onClick={() => void remove(item)} aria-label={`${item.name} 삭제`}>삭제</button>}</div></div>
  const form = <>
    <h4>연결 추가 / 수정</h4>
    <label>이름<input value={name} onChange={e => { setName(e.target.value); clearResults() }} /></label>
    <label>방식<select value={kind} onChange={e => { setKind(e.target.value); clearResults(); if (e.target.value === 'gemini') setUrl('https://generativelanguage.googleapis.com/v1beta/openai') }}><option value="openai">OpenAI 호환</option><option value="anthropic">Claude 방식</option><option value="gemini">Gemini API</option><option value="codex_exec">Codex CLI</option><option value="claude_cli">Claude Code CLI</option></select></label>
    <label>주소<input value={url} onChange={e => { setUrl(e.target.value); clearResults() }} placeholder={kind === 'codex_exec' ? 'codex 또는 실행 파일 경로' : kind === 'claude_cli' ? 'claude 또는 claude.exe 경로' : 'https://사내주소/v1 또는 http://127.0.0.1:11434'} /></label>
    <label>API 키<input type="text" autoComplete="off" spellCheck={false} value={key} onChange={e => setKey(e.target.value)} />{keyHint.toggle}{keyHint.folded && keyHint.text}</label>
    <label>분당 요청 수(비우면 제한 없음)<input type="number" min={1} max={10000} step={1} value={rpm} onChange={e => { setRpm(e.target.value); clearResults() }} /></label>
    {!keyHint.folded && keyHint.text}
    <div className="actions"><button disabled={pending || !name.trim() || !url.trim()} onClick={() => void discover()}>입력한 연결 시험</button>{testHint.toggle}<button disabled={pending || !name.trim() || !url.trim()} onClick={() => void save()}>연결 저장</button>{activeTest && <button onClick={() => { setMessage('시험을 중지하는 중…'); void stopTest().catch(e => setMessage(errorText(e))) }}>시험 중지</button>}</div>
    {testHint.folded && testHint.text}
    {activeTest && waitSeconds !== null && <p role="status">요청 한도 대기 {waitSeconds}초</p>}
    {!testHint.folded && testHint.text}
    {target === null && results}
  </>
  return <section id={onTested ? 'wizard-ollama' : undefined} className="card setup-form" aria-label="LLM 연결"><h3>연결</h3>
    {wizard ? <>{items.filter(item => item.name === 'ollama').map(row)}{target === 'ollama' && results}
      <details open={optionalOpen} onToggle={e => setOptionalOpen(e.currentTarget.open)}><summary>사내·외부 연결 추가(선택)</summary>{items.filter(item => item.name !== 'ollama').map(row)}{target !== null && target !== 'ollama' && results}{form}</details></>
      : <>{items.map(row)}{target !== null && results}{form}</>}
  </section>
}

export function Stages({ revision, group = 'general', onCliUseChanged }: {
  revision: number; group?: 'agent' | 'general'; onCliUseChanged?: (usesCli: boolean) => void
}) {
  const [items, setItems] = useState<Stage[]>([])
  const [models, setModels] = useState<ModelItem[]>([])
  const [endpoints, setEndpoints] = useState<Endpoint[]>([])
  const [selected, setSelected] = useState(group === 'agent' ? 'qa_main' : 'image_summary')
  const [draft, setDraft] = useState<Stage | null>(null)
  const [history, setHistory] = useState<History[] | null>(null)
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  useEffect(() => { let cancelled = false; void cachedRequest<{ items: Stage[] }>('/llm/stages').then(stages => { if (!cancelled) { setItems(stages.items); setDraft(stages.items.find(s => s.stage === selected) ?? null); setHistory(null) } }).catch(e => { if (!cancelled) setMessage(errorText(e)) }); return () => { cancelled = true } }, [selected])
  // 연결·모델 목록이 바뀌어도 고치던 단계 내용은 그대로 두고 선택지만 새로 읽는다.
  useEffect(() => {
    let cancelled = false
    void Promise.all([cachedRequest<{ items: ModelItem[] }>('/llm/models'), request<{ items: Endpoint[] }>('/llm/endpoints')])
      .then(([list, eps]) => { if (!cancelled) { setModels(list.items); setEndpoints(eps.items) } })
      .catch(e => { if (!cancelled) setMessage(errorText(e)) })
    return () => { cancelled = true }
  }, [revision])
  const cliNames = new Set(endpoints.filter(ep => isCliKind(ep.kind)).map(ep => ep.name))
  const usesCli = items.some(s => (s.group === 'agent' || s.stage === 'qa_image') && cliNames.has(s.endpoint))
  useEffect(() => { onCliUseChanged?.(usesCli) }, [onCliUseChanged, usesCli])
  const act = async (reset: boolean) => {
    if (!draft) return
    setPending(true); setMessage('')
    try {
      const toolMode = cli ? items.find(s => s.stage === selected)?.tool_mode ?? draft.tool_mode : draft.tool_mode
      const body = { endpoint: draft.endpoint, model: draft.model, effort: draft.effort, system_prompt: draft.system_prompt, retry_prompt: draft.retry_prompt, max_tokens: draft.max_tokens, num_ctx: draft.num_ctx, thinking_budget: draft.thinking_budget, ...(cli ? {} : { thinking: draft.thinking }), tool_mode: toolMode }
      const result = await request<Stage>(`/llm/stages/${selected}${reset ? '/reset' : ''}`, reset ? {} : body, undefined, reset ? 'POST' : 'PUT')
      setDraft(result); setItems(items.map(s => s.stage === result.stage ? result : s)); setHistory(null)
      setMessage(reset ? '기본 프롬프트로 되돌렸습니다.' : '단계를 저장했습니다.')
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  const showHistory = async () => { setPending(true); try { setHistory((await request<{ items: History[] }>(`/llm/stages/${selected}/history`)).items) } catch (e) { setMessage(errorText(e)) } finally { setPending(false) } }
  const choices = draft ? models.filter(m => m.endpoint === draft.endpoint) : []
  const cli = draft != null && cliNames.has(draft.endpoint)
  const pickEndpoint = (endpoint: string) => {
    if (!draft) return
    const first = models.find(m => m.endpoint === endpoint)
    setDraft({ ...draft, endpoint, model: endpoint === draft.endpoint ? draft.model : first?.model ?? '' })
  }
  const tokenInput = (label: string, field: 'max_tokens' | 'num_ctx', hint: string) => <label>{label}<input type="number" min={field === 'num_ctx' ? 512 : 16} step={256} value={draft?.[field] ?? ''} onChange={e => draft && setDraft({ ...draft, [field]: Number(e.target.value) })} /><FieldHint>{hint}</FieldHint></label>
  return <section className="card setup-form" aria-label={group === 'agent' ? '에이전트 단계 설정' : 'LLM 단계 설정'}><Titled title="단계"><p>저장하면 다음 LLM 호출부터 연결·모델·프롬프트·토큰 값이 바뀝니다. 가져오는 중에도 저장할 수 있습니다. 완료된 결과는 당시 모델·프롬프트 버전을 기록해 둡니다.</p></Titled>
    <label>단계 선택<select disabled={pending} value={selected} onChange={e => { if (e.target.value === selected) return; setSelected(e.target.value); setDraft(null); setHistory(null); setMessage('') }}>{items.filter(s => group === 'agent' ? s.group === 'agent' : s.group !== 'agent').sort((a, b) => group === 'agent' ? AGENT_ORDER.indexOf(a.stage) - AGENT_ORDER.indexOf(b.stage) : 0).map(s => <option key={s.stage} value={s.stage}>{LABELS[s.stage] ?? s.stage}</option>)}</select></label>
    {draft && <><p>프롬프트 버전 {draft.prompt_version} · {draft.is_default ? '기본값' : '사용자 설정'}</p><p>프롬프트 파일:<FieldHint inLabel={false}>편집기에서 직접 고쳐도 다음 호출부터 쓰입니다.</FieldHint> <code>{draft.prompt_path}</code></p>
      <label>단계 연결<select value={draft.endpoint} onChange={e => pickEndpoint(e.target.value)}>{endpoints.map(ep => <option key={ep.name} value={ep.name}>{ep.name}</option>)}</select></label>
      <label>단계 모델<select value={draft.model} onChange={e => setDraft({ ...draft, model: e.target.value })}>
        {draft.model && !choices.some(m => m.model === draft.model) && <option value={draft.model}>(목록에 없음) {draft.model}</option>}
        {!draft.model && <option value="">모델을 고르세요</option>}
        {choices.map(m => <option key={m.id} value={m.model}>{m.model}</option>)}
      </select></label>
      {choices.length === 0 && <p className="hint">이 연결의 모델이 목록에 없습니다. 연결 시험으로 모델을 저장하거나 모델 목록에서 추가하세요.</p>}
      {tokenInput('출력 최대 토큰', 'max_tokens', '한 번 응답의 최대 길이')}
      {tokenInput('문맥 길이(토큰)', 'num_ctx', '입력+출력 한도. 모델이 받는 최대 길이(예: 사내 모델 8192)로 맞추면 입력을 그 안으로 줄여 보냅니다.')}
      {!cli && <label>생각(추론)<select value={draft.thinking === null ? '' : String(draft.thinking)} onChange={e => setDraft({ ...draft, thinking: e.target.value === '' ? null : e.target.value === 'true' })}><option value="true">켬</option><option value="false">끔</option><option value="">모델 기본값</option></select><FieldHint>모델이 답하기 전에 생각할지 정합니다. 켜면 질문하기 과정에 생각 글이 보이고, 생각 글도 응답 길이 한도에 들어갑니다. 모델 기본값은 아무 값도 보내지 않습니다(네모트론은 켬).</FieldHint></label>}
      <label>추론 수준<select value={draft.effort ?? ''} onChange={e => setDraft({ ...draft, effort: e.target.value || null })}><option value="">기본</option>{['low', 'medium', 'high', 'xhigh', 'max'].map(e => <option key={e}>{e}</option>)}</select><FieldHint>생각의 깊이(OpenAI·Claude·CLI 연결). 생각을 켜고 끄는 것은 위 칸입니다.</FieldHint></label>
      {!cli && <label>생각 한도(토큰)<input type="number" min={128} max={131072} step={256} placeholder="모델 기본값" value={draft.thinking_budget ?? ''} onChange={e => setDraft({ ...draft, thinking_budget: e.target.value === '' ? null : Number(e.target.value) })} /><FieldHint>생각을 켤 때 쓸 최대 토큰. 사내·외부 OpenAI 호환 연결(NVIDIA 등)에만 보냅니다. 비우면 모델 기본값입니다. 네모트론은 추론 수준이 아니라 이 값으로만 생각 분량이 줄었습니다.</FieldHint></label>}
      {group === 'agent' && <label>도구 호출 방식
        {cli
          ? <select disabled value="cli"><option value="cli">CLI 구조화 출력(자동)</option></select>
          : <><select value={draft.tool_mode} onChange={e => setDraft({ ...draft, tool_mode: e.target.value as Stage['tool_mode'] })}><option value="native">표준 도구 호출</option><option value="json">JSON 방식</option></select><FieldHint>표준 도구 호출을 지원하지 않는 모델은 JSON 방식을 고르세요.</FieldHint></>}
      </label>}
      <label>시스템 프롬프트<textarea aria-label="시스템 프롬프트" rows={8} value={draft.system_prompt ?? ''} onChange={e => setDraft({ ...draft, system_prompt: e.target.value })} /></label>
      {selected === 'mail_interpretation' && <label>재시도 프롬프트<textarea aria-label="재시도 프롬프트" rows={4} value={draft.retry_prompt ?? ''} onChange={e => setDraft({ ...draft, retry_prompt: e.target.value })} /></label>}
      <div className="actions"><button disabled={pending || !draft.model.trim()} onClick={() => void act(false)}>단계 저장</button><button disabled={pending} onClick={() => void act(true)}>프롬프트 기본값 되돌리기</button><button disabled={pending} onClick={() => void showHistory()}>변경 이력</button></div>
    </>}
    {message && <p role="status">{message}</p>}
    {history && <div className="llm-history"><h4>변경 이력</h4>{history.length === 0 && <p>변경 이력이 없습니다.</p>}{history.map(h => <details key={h.id}><summary>{new Date(h.created_at).toLocaleString('ko-KR')} · 버전 {h.version} · {h.is_default ? '기본값' : '사용자 설정'}</summary><pre>{h.content}</pre></details>)}</div>}
  </section>
}

export function LlmSettings() {
  const [revision, setRevision] = useState(0)
  const changed = () => setRevision(r => r + 1)
  return <><h2>LLM 단계</h2><div className="llm-settings-grid"><div className="llm-settings-column"><Connections onSaved={changed} /><ModelList revision={revision} onChanged={changed} /></div><Stages revision={revision} /></div></>
}
