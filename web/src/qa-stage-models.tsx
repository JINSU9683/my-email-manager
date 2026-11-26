import { useEffect, useState } from 'react'
import { request } from './http.ts'
import type { Endpoint, ModelItem } from './llm-settings.tsx'

const errorText = (e: unknown) => e instanceof Error ? e.message : String(e)
type StageRow = { stage: string; endpoint: string; model: string }

/** 질문 탭 에이전트 일곱 단계의 연결·모델을 한 번에 바꾼다. 설정 → 에이전트 탭과 초기 구축 마법사 3단계가 함께 쓴다.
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
    void Promise.all([request<{ items: ModelItem[] }>('/llm/models'), request<{ items: Endpoint[] }>('/llm/endpoints'), request<{ items: StageRow[] }>('/llm/stages')])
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
  const apply = async () => {
    setPending(true); setMessage('')
    try {
      await request('/qa/settings/stages', { endpoint, model }, undefined, 'PUT')
      setCurrent({ stage: 'qa_main', endpoint, model }); onChanged?.(); setMessage('일곱 단계의 연결과 모델을 바꿨습니다.')
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  return <section className="card setup-form" aria-label={title}><h3>{title}</h3><p>{intro ?? '일곱 단계의 연결과 모델을 한 번에 바꿉니다. 다음 질문부터 쓰입니다.'}</p>
    {current && <p className="muted">지금 질문 단계 모델: {current.endpoint} · {current.model}</p>}
    <label>한꺼번에 바꿀 연결<select disabled={pending} value={endpoint} onChange={e => { setEndpoint(e.target.value); setModel(models.find(m => m.endpoint === e.target.value)?.model ?? '') }}>{endpoints.map(ep => <option key={ep.name} value={ep.name}>{ep.name}</option>)}</select></label>
    <label>한꺼번에 바꿀 모델<select disabled={pending} value={model} onChange={e => setModel(e.target.value)}>{!model && <option value="">모델을 고르세요</option>}{models.filter(m => m.endpoint === endpoint).map(m => <option key={m.id} value={m.model}>{m.model}</option>)}</select></label>
    <p className="muted">모델 목록에 있는 모델만 고를 수 있습니다. 새 연결의 모델은 연결 시험 뒤 저장하면 목록에 들어갑니다.</p>
    <div className="actions"><button disabled={pending || !endpoint || !model} onClick={() => void apply()}>일곱 단계에 적용</button></div>
    {message && <p role="status">{message}</p>}
  </section>
}
