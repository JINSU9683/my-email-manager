import { useEffect, useState } from 'react'
import { Check, ChevronDown, Cpu } from 'lucide-react'
import { cachedRequest, request } from './http'
import type { ModelItem } from './llm-settings.tsx'
import { usePortalContainer } from './components/qa-root'
import { Button } from './components/ui/button'
import { DropdownMenu, DropdownMenuContent, DropdownMenuGroup, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger } from './components/ui/dropdown-menu'

type MainStage = { stage: string; endpoint: string; model: string }

// 입력창에서 메인 에이전트(qa_main)의 연결·모델만 바꾼다. 설정 → 에이전트의 단계 저장과 같은 API다.
export function MainModelPicker({ disabled, onError, open, onOpenChange, onSaved }: {
  disabled: boolean
  onError: (message: string) => void
  open: boolean
  onOpenChange: (open: boolean) => void
  onSaved: () => void | Promise<void>
}) {
  const portalContainer = usePortalContainer()
  const [current, setCurrent] = useState<MainStage | null>(null)
  const [models, setModels] = useState<ModelItem[]>([])
  const [saving, setSaving] = useState(false)
  // 읽기 실패는 질문을 막지 않으므로 경고 대신 고르기만 끈다(단추 이름으로 알린다).
  useEffect(() => {
    let cancelled = false
    // 단계 전체 목록(프롬프트 포함)이 아니라 qa_main 하나만 읽고, 둘 다 고칠 때까지 기억해 둔다.
    void Promise.all([cachedRequest<MainStage>('/llm/stages/qa_main'), cachedRequest<{ items: ModelItem[] }>('/llm/models')])
      .then(([stage, list]) => { if (!cancelled) { setCurrent(stage); setModels(list.items) } })
      .catch(() => {})
    return () => { cancelled = true }
  }, [])
  const pick = async (item: ModelItem) => {
    if (current && item.endpoint === current.endpoint && item.model === current.model) return
    setSaving(true)
    try {
      const saved = await request<MainStage>('/llm/stages/qa_main', { endpoint: item.endpoint, model: item.model }, undefined, 'PUT')
      setCurrent(saved)
      await onSaved()
    } catch (e) { onError(e instanceof Error ? e.message : '메인 에이전트 모델을 바꾸지 못했습니다.') } finally { setSaving(false) }
  }
  const endpoints = [...new Set(models.map(m => m.endpoint))]
  const label = current ? `${current.model} · ${current.endpoint}` : '메인 에이전트 모델'
  // 입력 칸 아래에는 짧은 이름만(2026-11-26 e2e: "nvidia/nemotron-…-a12b · nvidia" 전체가 보였다).
  const short = current ? current.model.split('/').pop() ?? current.model : label
  return <DropdownMenu open={open} onOpenChange={onOpenChange}>
    <DropdownMenuTrigger asChild>
      <Button variant="ghost" size="sm" className="max-w-[60%] text-muted-foreground" disabled={disabled || saving || !current} aria-label={`메인 에이전트 모델: ${label}`} title={`${label}
${disabled ? '실행 중에는 바꿀 수 없습니다' : '다음 질문부터 적용됩니다'}`}>
        <Cpu /><span className="truncate">{short}</span><ChevronDown />
      </Button>
    </DropdownMenuTrigger>
    <DropdownMenuContent portalContainer={portalContainer} align="start" className="max-h-80 overflow-y-auto">
      <DropdownMenuLabel>메인 에이전트 모델 · 다음 질문부터</DropdownMenuLabel>
      {!models.length && <p className="px-2 py-1.5 text-sm text-muted-foreground">설정 → LLM 연결에서 모델을 추가하세요</p>}
      {endpoints.map((endpoint, i) => <DropdownMenuGroup key={endpoint}>
        {i > 0 && <DropdownMenuSeparator />}
        <DropdownMenuLabel className="text-xs text-muted-foreground">{endpoint}</DropdownMenuLabel>
        {models.filter(m => m.endpoint === endpoint).map(m => {
          const selected = current?.endpoint === m.endpoint && current.model === m.model
          return <DropdownMenuItem key={m.id} onSelect={() => void pick(m)} aria-checked={selected} role="menuitemradio">
            <Check className={selected ? '' : 'invisible'} /><span className="truncate">{m.model}</span>
          </DropdownMenuItem>
        })}
      </DropdownMenuGroup>)}
    </DropdownMenuContent>
  </DropdownMenu>
}
