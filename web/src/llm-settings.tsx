import { useEffect, useState } from 'react'
import { request } from './http.ts'

type Endpoint = { name: string; kind: string; base_url: string; allowed: string[]; has_key: boolean; test_supported: boolean }
type Stage = { stage: string; endpoint: string; model: string; effort: string | null; system_prompt: string | null; retry_prompt: string | null; prompt_version: string }
type History = { id: number; action: string; created_at: string; before: Stage; after: Stage }
type ModelItem = { id: number; endpoint: string; model: string; used_by: string[]; company_mail: boolean }
const LABELS: Record<string, string> = { triage: '등재 판정', image_text: '이미지 해석', image_summary: '이미지 요약', attachment_description: '첨부 설명', mail_interpretation: '메일 해석', query_rewrite: '질의 변환', eval_question: '평가 질문' }
const pairKey = (endpoint: string, model: string) => JSON.stringify([endpoint, model])
const errorText = (e: unknown) => e instanceof Error ? e.message : String(e)

// 쓸 모델을 "연결 / 모델" 항목으로 목록에 추가해 두고, 단계에서는 이 목록에서 고른다.
function ModelList({ revision, onChanged }: { revision: number; onChanged: () => void }) {
  const [items, setItems] = useState<ModelItem[]>([])
  const [endpoints, setEndpoints] = useState<Endpoint[]>([])
  const [endpoint, setEndpoint] = useState('')
  const [model, setModel] = useState('')
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  useEffect(() => {
    let cancelled = false
    void Promise.all([request<{ items: ModelItem[] }>('/llm/models'), request<{ items: Endpoint[] }>('/llm/endpoints')])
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
    setMessage('연결 시험 중…')
    const result = await request<{ ok: boolean; seconds: number; detail: string }>(`/llm/endpoints/${encodeURIComponent(item.endpoint)}/test`, { model: item.model })
    return `${item.endpoint} / ${item.model}: ${result.ok ? '성공' : '실패'} · ${result.detail} (${result.seconds}초)`
  })
  return <section className="card setup-form" aria-label="모델 목록"><h3>모델 목록</h3>
    <p className="muted">쓸 모델을 연결과 함께 추가해 두면 모든 단계에서 골라 쓸 수 있습니다. 단계가 쓰는 모델은 지울 수 없습니다.</p>
    {items.map(item => <div className="endpoint" key={item.id}><div><strong>{item.endpoint} / {item.model}</strong><p className="muted">{item.company_mail ? '회사 메일 허용' : '회사 메일 차단'} · {item.used_by.length ? `사용: ${item.used_by.map(s => LABELS[s] ?? s).join(', ')}` : '쓰는 단계 없음'}</p></div>
      <div className="actions"><button disabled={pending} onClick={() => void test(item)} aria-label={`${item.endpoint} / ${item.model} 연결 시험`}>연결 시험</button><button disabled={pending || item.used_by.length > 0} onClick={() => void remove(item)} aria-label={`${item.endpoint} / ${item.model} 삭제`}>삭제</button></div></div>)}
    <h4>모델 추가</h4>
    <label>추가할 모델의 연결<select value={endpoint} onChange={e => setEndpoint(e.target.value)}>{endpoints.map(ep => <option key={ep.name} value={ep.name}>{ep.name}</option>)}</select></label>
    <label>추가할 모델 이름<input value={model} onChange={e => setModel(e.target.value)} placeholder="예: gemma4:e4b" /></label>
    <div className="actions"><button disabled={pending || !endpoint || !model.trim()} onClick={() => void add()}>모델 추가</button></div>
    {message && <p role="status">{message}</p>}
  </section>
}

export function Connections({ onTested, onSaved }: { onTested?: (ok: boolean) => void; onSaved?: () => void }) {
  const [items, setItems] = useState<Endpoint[]>([])
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [kind, setKind] = useState('openai')
  const [key, setKey] = useState('')
  const [company, setCompany] = useState(false)
  const [model, setModel] = useState('gemma4:e4b')
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const refresh = async () => setItems((await request<{ items: Endpoint[] }>('/llm/endpoints')).items)
  useEffect(() => { void request<{ items: Endpoint[] }>('/llm/endpoints').then(data => setItems(data.items)).catch(e => setMessage(errorText(e))) }, [])
  const edit = async (item: Endpoint) => {
    setPending(true); setMessage('')
    try {
      const result = await request<{ api_key: string | null }>(`/llm/endpoints/${encodeURIComponent(item.name)}/key`)
      setName(item.name); setUrl(item.base_url); setKind(item.kind); setKey(result.api_key ?? ''); setCompany(item.allowed.includes('company_mail'))
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  const payload = () => ({ name, base_url: url, kind, allowed: company && kind !== 'codex_exec' ? ['public', 'company_mail'] : ['public'], ...(key ? { api_key: key } : {}) })
  const test = async (saved?: Endpoint) => {
    setPending(true); setMessage('연결 시험 중…')
    try {
      const result = await request<{ ok: boolean; seconds: number; detail: string }>(saved ? `/llm/endpoints/${encodeURIComponent(saved.name)}/test` : '/llm/endpoints/test', saved ? { model } : { ...payload(), model })
      setMessage(`${result.ok ? '성공' : '실패'} · ${result.detail} (${result.seconds}초)`)
      if (saved?.name === 'ollama') onTested?.(result.ok)
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  const save = async () => {
    setPending(true); setMessage('')
    try { await request('/llm/endpoints', payload()); await refresh(); onSaved?.(); if (name === 'ollama') onTested?.(false); setMessage('연결을 저장했습니다. 저장된 연결로 시험할 수 있습니다.') }
    catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  return <section className="card setup-form" aria-label="LLM 연결"><h3>연결</h3>
    {onTested && <p>저장된 로컬 Ollama 연결 시험에 성공해야 다음 단계로 갈 수 있습니다. 필요한 모델: gemma4:e4b, qwen3-vl:8b-instruct</p>}
    <label>연결 시험 모델<input value={model} onChange={e => setModel(e.target.value)} /></label>
    {items.map(item => <div className="endpoint" key={item.name}><div><strong>{item.name}</strong> · {item.kind === 'codex_exec' ? 'Codex CLI' : item.kind === 'anthropic' ? 'Claude 방식' : 'OpenAI 호환'} · {item.base_url}<p className="muted">{item.allowed.includes('company_mail') ? '회사 메일 허용' : 'public만 허용 · 회사 메일 차단'} · 연결 시험 {item.test_supported ? '지원' : '미지원'}</p></div><div className="actions"><button disabled={pending} onClick={() => void edit(item)} aria-label={`${item.name} 수정`}>수정</button><button disabled={pending || !model.trim() || !item.test_supported} onClick={() => void test(item)}>연결 시험</button></div></div>)}
    <h4>연결 추가 / 수정</h4>
    <label>이름<input value={name} onChange={e => setName(e.target.value)} /></label>
    <label>방식<select value={kind} onChange={e => { setKind(e.target.value); if (e.target.value === 'codex_exec') setCompany(false) }}><option value="openai">OpenAI 호환</option><option value="anthropic">Claude 방식</option><option value="codex_exec">Codex CLI</option></select></label>
    <label>주소<input value={url} onChange={e => setUrl(e.target.value)} placeholder={kind === 'codex_exec' ? 'codex 또는 실행 파일 경로' : 'http://127.0.0.1:11434'} /></label>
    <label>API 키<input type="text" autoComplete="off" spellCheck={false} value={key} onChange={e => setKey(e.target.value)} /></label>
    <p className="muted">이 PC의 화면에는 저장된 키가 그대로 보입니다. Windows 자격 증명 관리자에 저장하며 빈 칸이면 기존 키를 유지합니다.</p>
    <label><input type="checkbox" checked={company} disabled={kind === 'codex_exec'} onChange={e => setCompany(e.target.checked)} />회사 메일 전송 허용(로컬 또는 사내 연결만)</label>
    {kind === 'codex_exec' && <p className="hint">Codex CLI 연결 시험을 지원합니다. public 데이터만 전송할 수 있습니다.</p>}
    <div className="actions"><button disabled={pending || !name.trim() || !url.trim() || !model.trim()} onClick={() => void test()}>입력한 연결 시험</button><button disabled={pending || !name.trim() || !url.trim()} onClick={() => void save()}>연결 저장</button></div>
    <p className="muted">입력한 연결 시험은 저장하지 않습니다. 저장 후 선택한 단계에 적용됩니다.</p>
    {message && <p role="status">{message}</p>}
  </section>
}

function Stages({ revision }: { revision: number }) {
  const [items, setItems] = useState<Stage[]>([])
  const [models, setModels] = useState<ModelItem[]>([])
  const [selected, setSelected] = useState('image_summary')
  const [draft, setDraft] = useState<Stage | null>(null)
  const [history, setHistory] = useState<History[] | null>(null)
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  useEffect(() => { let cancelled = false; void request<{ items: Stage[] }>('/llm/stages').then(stages => { if (!cancelled) { setItems(stages.items); setDraft(stages.items.find(s => s.stage === selected) ?? null); setHistory(null) } }).catch(e => { if (!cancelled) setMessage(errorText(e)) }); return () => { cancelled = true } }, [selected])
  // 모델 목록이 바뀌어도 고치던 단계 내용은 그대로 두고 선택지만 새로 읽는다.
  useEffect(() => { let cancelled = false; void request<{ items: ModelItem[] }>('/llm/models').then(list => { if (!cancelled) setModels(list.items) }).catch(e => { if (!cancelled) setMessage(errorText(e)) }); return () => { cancelled = true } }, [revision])
  const act = async (reset: boolean) => {
    if (!draft) return
    setPending(true); setMessage('')
    try {
      const result = await request<Stage>(`/llm/stages/${selected}${reset ? '/reset' : ''}`, reset ? {} : { endpoint: draft.endpoint, model: draft.model, effort: draft.effort, system_prompt: draft.system_prompt, retry_prompt: draft.retry_prompt }, undefined, reset ? 'POST' : 'PUT')
      setDraft(result); setItems(items.map(s => s.stage === result.stage ? result : s)); setHistory(null)
      setMessage(reset ? '기본 프롬프트로 되돌렸습니다.' : '단계를 저장했습니다.')
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  const showHistory = async () => { try { setHistory((await request<{ items: History[] }>(`/llm/stages/${selected}/history`)).items) } catch (e) { setMessage(errorText(e)) } }
  return <section className="card setup-form" aria-label="LLM 단계 설정"><h3>단계</h3><p>저장하면 다음 LLM 호출부터 연결·모델·프롬프트가 바뀝니다. 적재 중에도 저장할 수 있습니다. 완료된 결과는 당시 모델·프롬프트 버전을 기록해 둡니다.</p>
    <label>단계 선택<select value={selected} onChange={e => { setSelected(e.target.value); setMessage('') }}>{items.map(s => <option key={s.stage} value={s.stage}>{LABELS[s.stage] ?? s.stage}</option>)}</select></label>
    {draft && <><p>프롬프트 버전 {draft.prompt_version}</p>
      <label>단계 모델<select value={pairKey(draft.endpoint, draft.model)} onChange={e => { const [endpoint, model] = JSON.parse(e.target.value) as [string, string]; setDraft({ ...draft, endpoint, model }) }}>
        {!models.some(m => m.endpoint === draft.endpoint && m.model === draft.model) && <option value={pairKey(draft.endpoint, draft.model)}>(목록에 없음) {draft.endpoint} / {draft.model}</option>}
        {models.map(m => <option key={m.id} value={pairKey(m.endpoint, m.model)}>{m.endpoint} / {m.model}{m.company_mail ? '' : ' · 회사 메일 차단'}</option>)}
      </select></label>
      <p className="muted">모델은 왼쪽 모델 목록에 추가한 항목에서 고릅니다.</p>
      <label>추론 수준<select value={draft.effort ?? ''} onChange={e => setDraft({ ...draft, effort: e.target.value || null })}><option value="">기본</option>{['low', 'medium', 'high', 'xhigh', 'max'].map(e => <option key={e}>{e}</option>)}</select></label>
      <label>시스템 프롬프트<textarea aria-label="시스템 프롬프트" rows={8} value={draft.system_prompt ?? ''} onChange={e => setDraft({ ...draft, system_prompt: e.target.value })} /></label>
      {selected === 'mail_interpretation' && <label>재시도 프롬프트<textarea aria-label="재시도 프롬프트" rows={4} value={draft.retry_prompt ?? ''} onChange={e => setDraft({ ...draft, retry_prompt: e.target.value })} /></label>}
      <div className="actions"><button disabled={pending || !draft.model.trim()} onClick={() => void act(false)}>단계 저장</button><button disabled={pending} onClick={() => void act(true)}>프롬프트 기본값 되돌리기</button><button disabled={pending} onClick={() => void showHistory()}>변경 이력</button></div>
    </>}
    {message && <p role="status">{message}</p>}
    {history && <div className="llm-history"><h4>변경 이력</h4>{history.length === 0 && <p>변경 이력이 없습니다.</p>}{history.map(h => <details key={h.id}><summary>{new Date(h.created_at).toLocaleString('ko-KR')} · {h.action === 'reset' ? '기본값 복원' : '수정'} · 버전 {h.before.prompt_version} → {h.after.prompt_version}</summary><p>{h.before.endpoint} / {h.before.model} → {h.after.endpoint} / {h.after.model}</p><p>변경 전</p><pre>{h.before.system_prompt}</pre><p>변경 후</p><pre>{h.after.system_prompt}</pre>{(h.before.retry_prompt || h.after.retry_prompt) && <><p>재시도 변경 전</p><pre>{h.before.retry_prompt}</pre><p>재시도 변경 후</p><pre>{h.after.retry_prompt}</pre></>}</details>)}</div>}
  </section>
}

export function LlmSettings() {
  const [revision, setRevision] = useState(0)
  const changed = () => setRevision(r => r + 1)
  return <><h2>LLM 단계</h2><div className="llm-settings-grid"><div className="llm-settings-column"><Connections onSaved={changed} /><ModelList revision={revision} onChanged={changed} /></div><Stages revision={revision} /></div></>
}
