import { useEffect, useState } from 'react'
import { cachedRequest, request } from './http.ts'
import type { Endpoint, ModelItem } from './llm-settings.tsx'
import { Titled } from './info.tsx'
import { useHint } from './hint.tsx'

const errorText = (e: unknown) => e instanceof Error ? e.message : String(e)
type StageRow = { stage: string; endpoint: string; model: string }

/** 질문 탭 에이전트 여덟 단계의 연결·모델을 한 번에 바꾼다. 설정 → 에이전트 탭과 초기 구축 마법사 3단계가 함께 쓴다.
 *  revision이 바뀌면(마법사에서 연결·모델을 새로 저장하면) 목록을 다시 읽는다. */
export function QaStageModels({ onChanged, revision = 0, intro, title = '한꺼번에 바꾸기' }: { onChanged?: () => void; revision?: number; intro?: string; title?: string }) {
  const [models, setModels] = useState<ModelItem[]>([])
  const [endpoints, setEndpoints] = useState<Endpoint[]>([])
  const [current, setCurrent] = useState<StageRow | null>(null)
  const [endpoint, setEndpoint] = useState('')
  const [model, setModel] = useState('')
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  useEffect(() => {
    let cancelled = false
    void Promise.all([cachedRequest<{ items: ModelItem[] }>('/llm/models'), request<{ items: Endpoint[] }>('/llm/endpoints'), cachedRequest<{ items: StageRow[] }>('/llm/stages')])
      .then(([list, eps, stages]) => {
        if (cancelled) return
        setModels(list.items); setEndpoints(eps.items)
        const now = stages.items.find(s => s.stage === 'qa_main') ?? null
        setCurrent(now)
        // 처음 고른 값은 지금 쓰는 모델이다. 목록 첫 모델(채점 기본 모델 등)을 고르면 적용 한 번에 질문 단계가 엉뚱한 연결로 바뀐다.
        setEndpoint(e => e || (now?.endpoint ?? eps.items[0]?.name ?? '')); setModel(m => m || (now?.model ?? ''))
      })
      .catch(e => { if (!cancelled) setMessage(errorText(e)) })
    return () => { cancelled = true }
  }, [revision])
  const modelHint = useHint('모델 목록에 있는 모델만 고를 수 있습니다. 새 연결의 모델은 연결 시험 뒤 저장하면 목록에 들어갑니다.', { inLabel: true })
  const apply = async () => {
    setPending(true); setMessage('')
    try {
      await request('/qa/settings/stages', { endpoint, model }, undefined, 'PUT')
      setCurrent({ stage: 'qa_main', endpoint, model }); onChanged?.(); setMessage('여덟 단계의 연결과 모델을 바꿨습니다.')
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  return <section className="card setup-form" aria-label={title}><Titled title={title}><p>{intro ?? '여덟 단계의 연결과 모델을 한 번에 바꿉니다. 다음 질문부터 쓰입니다.'}</p></Titled>
    {current && <p className="muted">지금 질문 단계 모델: {current.endpoint} · {current.model}</p>}
    <label>한꺼번에 바꿀 연결<select disabled={pending} value={endpoint} onChange={e => { setEndpoint(e.target.value); setModel(models.find(m => m.endpoint === e.target.value)?.model ?? '') }}>{endpoints.map(ep => <option key={ep.name} value={ep.name}>{ep.name}</option>)}</select></label>
    <label>한꺼번에 바꿀 모델<select disabled={pending} value={model} onChange={e => setModel(e.target.value)}>{!model && <option value="">모델을 고르세요</option>}{models.filter(m => m.endpoint === endpoint).map(m => <option key={m.id} value={m.model}>{m.model}</option>)}</select>{modelHint.toggle}{modelHint.folded && modelHint.text}</label>
    {!modelHint.folded && modelHint.text}
    <div className="actions"><button disabled={pending || !endpoint || !model} onClick={() => void apply()}>여덟 단계에 적용</button></div>
    {message && <p role="status">{message}</p>}
  </section>
}

// 초기 구축 마법사에서 질문 밖 단계의 모델도 고른다(2026-11-26 e2e: 해석·등재 판정은 설정에서 단계마다 바꿔야 했다).
const STAGE_GROUPS = [
  { label: 'AI 정리', stages: ['attachment_description', 'thread_card', 'thread_card_issues', 'thread_card_detail', 'mail_interpretation', 'signature_fields', 'person_card'], hint: '첨부 설명·스레드 카드·메일 요약·서명 정리·인물 카드' },
  { label: '이미지 텍스트화·요약', stages: ['image_text', 'image_summary'], hint: '이미지를 읽는 모델(비전 모델)이어야 합니다' },
  { label: '등재 판정', stages: ['triage'], hint: '메일을 검색에 넣을지 정합니다' },
]

export function StageGroupModels({ revision = 0 }: { revision?: number }) {
  const [models, setModels] = useState<ModelItem[]>([])
  const [stages, setStages] = useState<StageRow[]>([])
  const [choice, setChoice] = useState<Record<string, string>>({})
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  useEffect(() => {
    let cancelled = false
    void Promise.all([cachedRequest<{ items: ModelItem[] }>('/llm/models'), cachedRequest<{ items: StageRow[] }>('/llm/stages')])
      .then(([list, rows]) => { if (!cancelled) { setModels(list.items); setStages(rows.items); setChoice({}) } })
      .catch(e => { if (!cancelled) setMessage(errorText(e)) })
    return () => { cancelled = true }
  }, [revision])
  const key = (m: { endpoint: string; model: string }) => `${m.endpoint}\u0000${m.model}`
  const apply = async (group: (typeof STAGE_GROUPS)[number]) => {
    const picked = models.find(m => key(m) === choice[group.label])
    if (!picked) return
    setPending(true); setMessage('')
    try {
      for (const stage of group.stages) await request(`/llm/stages/${stage}`, { endpoint: picked.endpoint, model: picked.model }, undefined, 'PUT')
      setStages(rows => rows.map(r => group.stages.includes(r.stage) ? { ...r, endpoint: picked.endpoint, model: picked.model } : r))
      setChoice(c => ({ ...c, [group.label]: '' }))
      setMessage(`${group.label} 단계에 ${picked.endpoint} · ${picked.model}을(를) 적용했습니다.`)
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  return <section className="card setup-form" aria-label="AI 정리·등재 판정 모델"><h3>AI 정리·등재 판정 모델</h3>
    <p>AI 정리와 등재 판정이 쓸 모델을 고릅니다(선택 사항). 고르지 않으면 로컬 기본 모델을 씁니다. 나중에 설정 → LLM 단계에서 단계마다 바꿀 수 있습니다.</p>
    {STAGE_GROUPS.map(group => { const now = stages.find(s => s.stage === group.stages[0]); return <div key={group.label} className="stage-group">
      <label>{group.label} <small className="muted">· {group.hint} · 지금 {now ? `${now.endpoint} · ${now.model}` : '—'}</small>
        <select disabled={pending} value={choice[group.label] ?? ''} onChange={e => setChoice(c => ({ ...c, [group.label]: e.target.value }))}><option value="">바꾸지 않음</option>{models.map(m => <option key={m.id} value={key(m)}>{m.endpoint} · {m.model}</option>)}</select></label>
      <button disabled={pending || !choice[group.label]} onClick={() => void apply(group)}>적용</button></div> })}
    {message && <p role="status">{message}</p>}
  </section>
}
