import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'
import { HttpError, request } from './http.ts'
import { invocationLabel, type ListedSkill } from './slash-commands'

// 설정 → 도구: 에이전트별 도구·스킬 목록, 설명·인자 팝업, 켜고 끄기(에이전트 도구·스킬 설정 설계, 2026-12-03).
type Schema = {
  type?: string; description?: string; enum?: unknown[]; default?: unknown
  minLength?: number; maxLength?: number; minimum?: number; maximum?: number; minItems?: number; maxItems?: number
  properties?: Record<string, Schema>; required?: string[]; items?: Schema; anyOf?: Schema[]; oneOf?: Schema[]
}
type Tool = { name: string; group: 'builtin' | 'custom'; description: string; parameters: Schema; chars: number; enabled: boolean; configured_enabled: boolean; available: boolean; required: boolean; auto: boolean; note: string | null }
type SkillItem = ListedSkill & { body: string; origin: 'package' | 'config' }
type Agent = { stage: string; label: string; note: string | null; tools: Tool[]; skills: SkillItem[] | null }
type Opened = { tool: Tool } | { skill: SkillItem }
type Row = { name: string; type: string; required: boolean; limits: string; description: string }
type Catalog = { agents: Agent[] }
type Changes = { tools?: Record<string, boolean>; skills?: Record<string, boolean> }
type SaveResult = Catalog | { error: string }

// 설정 하위 탭을 오가는 동안에도 같은 저장 요청을 기다린다.
let saving: Promise<SaveResult> | null = null

const GROUPS: { key: Tool['group']; label: string }[] = [{ key: 'builtin', label: '기본 도구' }, { key: 'custom', label: '커스텀 도구' }]
const TYPES: Record<string, string> = { string: '문자', integer: '정수', number: '숫자', boolean: '참·거짓', array: '목록', object: '묶음' }
const number = (n: number) => n.toLocaleString('ko-KR')
const switchable = (tool: Tool) => !tool.required && !tool.auto

function errorReason(error: unknown): string {
  if (error instanceof HttpError) return error.message
  if (error instanceof TypeError) return '서버에 연결할 수 없습니다.'
  return '오류가 발생했습니다.'
}

function typeText(schema: Schema): string {
  if (schema.anyOf || schema.oneOf) return (schema.anyOf ?? schema.oneOf ?? []).map(typeText).join(' 또는 ')
  if (schema.type === 'array' && schema.items) return `${typeText(schema.items)} 목록`
  return TYPES[schema.type ?? ''] ?? schema.type ?? '—'
}

function limitText(schema: Schema): string {
  const parts: string[] = []
  if (schema.enum) parts.push(`고를 값: ${schema.enum.map(String).join(' · ')}`)
  if (schema.minLength != null || schema.maxLength != null) parts.push(`${schema.minLength ?? 0}~${schema.maxLength ?? ''}자`)
  if (schema.minimum != null || schema.maximum != null) parts.push(`${schema.minimum ?? ''}~${schema.maximum ?? ''}`)
  if (schema.minItems != null || schema.maxItems != null) parts.push(`${schema.minItems ?? 0}~${schema.maxItems ?? ''}개`)
  if (schema.default !== undefined) parts.push(`기본 ${JSON.stringify(schema.default)}`)
  return parts.join(', ')
}

// 중첩 인자(목록 안 묶음, 여러 형식)는 "부모.자식" 이름으로 펼친다.
function rows(schema: Schema, prefix = ''): Row[] {
  const out: Row[] = []
  for (const [name, child] of Object.entries(schema.properties ?? {})) {
    const full = prefix ? `${prefix}.${name}` : name
    out.push({ name: full, type: typeText(child), required: (schema.required ?? []).includes(name), limits: limitText(child), description: child.description ?? '' })
    if (child.properties) out.push(...rows(child, full))
    if (child.items?.properties) out.push(...rows(child.items, `${full}[]`))
    for (const variant of child.anyOf ?? child.oneOf ?? []) if (variant.properties) out.push(...rows(variant, full))
  }
  return out
}

function ToolDetail({ tool }: { tool: Tool }) {
  const args = rows(tool.parameters)
  return <>
    <p className="tool-detail-description">{tool.description}</p>
    <p className="muted">도구 정의 {number(tool.chars)}자{!tool.available ? ' · 지금 안 쓰임' : ''}{tool.required ? ' · 필수' : ''}{tool.note ? ` · ${tool.note}` : ''}</p>
    {args.length ? <div className="table-scroll"><table className="list tool-args"><thead><tr><th>인자</th><th>형식</th><th>필수</th><th>제한</th><th>설명</th></tr></thead>
      <tbody>{args.map(row => <tr key={row.name}><td><code>{row.name}</code></td><td>{row.type}</td><td>{row.required ? '필수' : '선택'}</td><td>{row.limits || '—'}</td><td>{row.description || '—'}</td></tr>)}</tbody></table></div>
      : <p className="muted">인자 없음</p>}
  </>
}

function SkillDetail({ skill }: { skill: SkillItem }) {
  return <>
    <p>{skill.description}</p>
    <p className="muted">{skill.origin === 'config' ? '설정 폴더 스킬' : '기본 스킬'}</p>
    <pre className="tool-skill-body">{skill.body}</pre>
  </>
}

// 질문 탭의 대화 상자(components/ui/dialog)는 질문 테마 안에서만 그려져 설정 화면에서는 기본 <dialog>를 쓴다.
function Modal({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current
    if (dialog && !dialog.open) dialog.showModal()
    return () => dialog?.close()
  }, [])
  return <dialog ref={ref} className="tool-detail" aria-labelledby="tool-detail-title" onClose={onClose} onClick={event => {
    const dialog = event.currentTarget
    if (event.target !== dialog) return
    const { left, right, top, bottom } = dialog.getBoundingClientRect()
    if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) dialog.close()
  }}>
    <div className="tool-detail-head"><h3 id="tool-detail-title">{title}</h3><button type="button" onClick={() => ref.current?.close()}>닫기</button></div>
    {children}
  </dialog>
}

function Switch({ checked, label, describedBy, title, disabled, onChange, role = 'switch' }: { checked: boolean | 'mixed'; label: string; describedBy?: string; title?: string; disabled?: boolean; onChange: () => void; role?: 'switch' | 'checkbox' }) {
  return <button type="button" role={role} className="switch" aria-checked={checked} aria-label={label} aria-describedby={describedBy} title={title} disabled={disabled} onClick={onChange} />
}

export function ToolSettings() {
  const [agents, setAgents] = useState<Agent[] | null>(null)
  const [stage, setStage] = useState('qa_main')
  const [query, setQuery] = useState('')
  const [opened, setOpened] = useState<Opened | null>(null)
  const [pending, setPending] = useState(saving !== null)
  const [lastSave, setLastSave] = useState<SaveResult | null>(null)
  const [loadError, setLoadError] = useState('')
  const tabList = useRef<HTMLDivElement>(null)
  useEffect(() => {
    let cancelled = false
    const load = async () => {
      try {
        if (saving) {
          const result = await saving
          if (cancelled) return
          setLastSave(result)
        }
        const { agents } = await request<Catalog>('/qa/tools', undefined, undefined, 'GET')
        if (!cancelled) setAgents(agents)
      } catch (error) {
        if (!cancelled) setLoadError(`도구 목록을 불러오지 못했습니다. ${errorReason(error)}`)
      } finally {
        if (!cancelled) setPending(false)
      }
    }
    void load()
    return () => { cancelled = true }
  }, [])
  const current = agents?.find(agent => agent.stage === stage) ?? null
  const shown = useMemo(() => {
    const needle = query.trim().toLowerCase()
    return (current?.tools ?? []).filter(tool => !needle || tool.name.toLowerCase().includes(needle) || tool.description.toLowerCase().includes(needle))
  }, [current, query])
  const save = async (agent: Agent, changes: Changes) => {
    if (saving) return
    setPending(true)
    saving = request<Catalog>(`/qa/tools/${agent.stage}`, changes, undefined, 'PUT')
      .catch((error: unknown) => ({ error: error instanceof TypeError ? `다시 시도하세요: ${errorReason(error)}` : errorReason(error) }))
      .finally(() => { saving = null })
    const result = await saving
    if ('agents' in result) setAgents(result.agents)
    setLastSave(result)
    setPending(false)
  }
  const selectAgent = (agent: Agent) => {
    setStage(agent.stage)
    setQuery('')
  }
  const moveAgent = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (!agents || (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight')) return
    event.preventDefault()
    const offset = event.key === 'ArrowRight' ? 1 : -1
    const next = (index + offset + agents.length) % agents.length
    selectAgent(agents[next])
    tabList.current?.querySelectorAll<HTMLButtonElement>('[role="tab"]')[next]?.focus()
  }
  const toolCount = current?.tools.length ?? 0
  const enabledTools = current?.tools.filter(tool => tool.enabled) ?? []
  const anyOff = current?.tools.some(tool => switchable(tool) && !tool.configured_enabled) ?? false
  const saveError = lastSave && 'error' in lastSave ? lastSave.error : ''
  const saveMessage = pending ? '저장 중…' : saveError ? `저장하지 못했습니다. ${saveError}` : lastSave ? '저장했습니다' : ''
  return <section className="card tool-settings" aria-label="도구와 스킬"><h3>도구와 스킬</h3>
    <p className="muted">에이전트마다 쓸 수 있는 도구와 스킬입니다. 이름을 누르면 설명과 인자를 봅니다. 바꾸면 바로 저장되고 다음 질문부터 적용됩니다.</p>
    {agents && <div ref={tabList} className="actions" role="tablist" aria-label="에이전트 고르기">{agents.map((agent, index) => <button key={agent.stage} type="button" className="tab" id={`tool-tab-${agent.stage}`} role="tab" aria-selected={agent.stage === stage} aria-controls="agent-tool-panel" tabIndex={agent.stage === stage ? 0 : -1} onClick={() => selectAgent(agent)} onKeyDown={event => moveAgent(event, index)}>{agent.label}</button>)}</div>}
    <p className={`tool-save-status ${saveError && !pending ? 'error' : 'muted'}`} role="status">{saveMessage}</p>
    {loadError && <p className="error" role="alert">{loadError}</p>}
    {current && <div id="agent-tool-panel" role="tabpanel" aria-labelledby={`tool-tab-${current.stage}`}>
      <p className="muted">{current.label} · 도구 {toolCount}개(켜짐 {enabledTools.length}){current.skills ? ` · 스킬 ${current.skills.length}개` : ''}{toolCount ? ` · 켜진 도구 설명 ${number(enabledTools.reduce((sum, tool) => sum + tool.chars, 0))}자` : ''}</p>
      {current.note && <p>{current.note}</p>}
      {toolCount > 0 && <label>도구 찾기<input type="search" value={query} onChange={e => setQuery(e.target.value)} placeholder="이름·설명" /></label>}
      {toolCount > 0 && GROUPS.map(group => {
        const all = current.tools.filter(tool => tool.group === group.key)
        const items = shown.filter(tool => tool.group === group.key)
        const toggles = all.filter(switchable)
        const on = toggles.filter(tool => tool.configured_enabled).length
        const state = on === toggles.length ? true : on === 0 ? false : 'mixed'
        const next = state !== true
        return <div key={group.key} className="tool-group">
          <div className="tool-group-head"><h4>{group.label} ({all.filter(tool => tool.enabled).length}/{all.length})</h4>
            {toggles.length > 0 && <Switch role="checkbox" checked={state} label={`${group.label} 모두 켜기`} title={`필수·자동 도구를 뺀 ${toggles.length}개를 모두 ${next ? '켜기' : '끄기'}(찾기로 숨긴 도구 포함)`} disabled={pending} onChange={() => {
              const changed = toggles.filter(tool => tool.configured_enabled !== next)
              void save(current, { tools: Object.fromEntries(changed.map(tool => [tool.name, next])) })
            }} />}</div>
          {items.length ? <ul aria-label={group.label}>{items.map(tool => {
            const reason = tool.required ? '답을 내는 데 필요한 필수 도구입니다' : tool.note
            const reasonId = reason ? `tool-reason-${tool.name}` : undefined
            return <li key={tool.name} className="tool-row">
              <button type="button" className="link" onClick={() => setOpened({ tool })}>{tool.name}</button>
              <span className="tool-desc muted" title={tool.description}>{tool.description}</span>
              <span className="tool-tags">{!tool.available && <small>지금 안 쓰임</small>}{reason && <small id={reasonId} className={tool.required ? undefined : 'muted'}>{reason}</small>}<small className="muted">{number(tool.chars)}자</small></span>
              <Switch checked={tool.configured_enabled} label={`${tool.name} 켜기`} describedBy={reasonId} disabled={pending || !switchable(tool)} onChange={() => void save(current, { tools: { [tool.name]: !tool.configured_enabled } })} />
            </li>
          })}</ul> : <p className="muted">{all.length ? '찾은 도구 없음' : `${group.label} 없음`}</p>}
        </div>
      })}
      {anyOff && <p className="hint">끈 도구는 다음 질문부터 빠집니다. 프롬프트가 이 도구를 언급하면 모델이 부르려다 거절될 수 있습니다.</p>}
      {current.skills && <div className="tool-group"><div className="tool-group-head"><h4>스킬</h4></div>
        {current.skills.length ? <ul aria-label="스킬">{current.skills.map(skill => <li key={skill.name} className="tool-row">
          <button type="button" className="link" onClick={() => setOpened({ skill })}>/{skill.name}</button>
          <span className="tool-desc muted" title={skill.description}>{skill.description}</span>
          <span className="tool-tags"><small className="muted">{invocationLabel(skill.invocation)}</small><small className="muted">{skill.origin === 'config' ? '설정 폴더' : '기본'}</small></span>
          <Switch checked={skill.enabled} label={`${skill.name} 켜기`} disabled={pending} onChange={() => void save(current, { skills: { [skill.name]: !skill.enabled } })} />
        </li>)}</ul> : <p className="muted">스킬 없음</p>}
      </div>}
    </div>}
    {opened && <Modal key={'tool' in opened ? `tool:${opened.tool.name}` : `skill:${opened.skill.name}`} title={'tool' in opened ? opened.tool.name : opened.skill.name} onClose={() => setOpened(null)}>
      {'tool' in opened ? <ToolDetail tool={opened.tool} /> : <SkillDetail skill={opened.skill} />}
    </Modal>}
  </section>
}
