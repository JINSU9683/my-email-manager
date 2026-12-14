import { request } from './http'
import { coreArgument, indexToolActivity, isSubagent, type QaEvent, type QaFailure } from './qa-events'

export type CallRow = {
  key: string
  span?: string
  parent?: string
  timing?: Record<string, unknown>
  truncated?: boolean
  seq?: number
  indexed?: boolean
  kind: '모델' | '도구' | '서브에이전트' | '터미널' | '기타'
  name: string
  status?: string
  start?: number
  seconds?: number
  input?: unknown
  output?: unknown
  summary?: QaEvent['summary']
  raw: unknown
  error?: string
  detail?: boolean
}

export function eventCalls(events: QaEvent[], running: boolean): CallRow[] {
  const tools = indexToolActivity(events)
  const models = new Map<number, QaEvent>()
  const steps = new Map<string, QaEvent>()
  for (const e of events) {
    if (e.type === 'model_end' && e.call != null) models.set(e.call, e)
    if (e.type === 'subagent_step' && e.id && e.status !== 'running') steps.set(e.id, e)
  }
  const rows: CallRow[] = []
  for (const e of events) {
    let end: QaEvent | undefined
    let kind: CallRow['kind']
    if (e.type === 'model_start') {
      kind = '모델'
      if (e.call != null) end = models.get(e.call)
    } else if (e.type === 'tool_start') {
      kind = isSubagent(e.name) ? '서브에이전트' : '도구'
      end = tools.get(e.seq)?.end
    } else if (e.type === 'subagent_step' && e.status === 'running') {
      kind = e.name === 'sh' ? '터미널' : '도구'
      if (e.id) end = steps.get(e.id)
    } else continue
    rows.push({
      span: e.type === 'model_start' ? (e.call != null ? 'm' + e.call : undefined)
        : e.id ? (e.type === 'tool_start' ? 't:' : 's:') + e.id : undefined,
      key: 'event-' + e.seq, seq: e.seq, kind,
      parent: e.parent_id ? 't:' + e.parent_id : undefined,
      name: e.name ?? e.stage ?? kind, input: e.args, summary: end?.summary,
      start: e.t, seconds: end?.seconds ?? (end ? end.t - e.t : undefined),
      status: end?.status ?? (running ? 'running' : undefined),
      error: end?.code ?? end?.error, raw: { start: e, end },
    })
  }
  return rows
}

// 식별자가 없는 예전 파일은 반복 호출 순서가 달라질 수 있어 별도로 표시한다.
export function legacyCalls(lines: string[]): CallRow[] {
  return lines.map((line, i) => {
    let data
    try { data = JSON.parse(line) } catch { data = null }
    const model = data?.kind === 'model'
    const tool = data?.kind === 'tool'
    return {
      key: 'legacy-' + i, detail: true,
      kind: model ? '모델' : tool ? '도구' : '기타',
      name: String(data?.name ?? data?.stage ?? data?.kind ?? '기록 ' + (i + 1)),
      input: model ? { messages: data.messages, tools: data.tools } : data?.args,
      output: model ? { response: data.response, tool_calls: data.tool_calls } : data?.result,
      status: data?.status, error: data?.error != null ? String(data.error) : undefined,
      raw: data ?? line,
    }
  })
}

export type TraceRecord = {
  seq: number; span: string; parent?: string; phase?: string; kind: string; t?: number
  name?: string; stage?: string; model?: string; status?: string; seconds?: number
  input?: unknown; output?: unknown; args?: unknown; result?: unknown; truncated?: unknown
  error?: string | { message?: string; exception?: string }; exception?: string; message?: string
  started_at?: string; ended_at?: string; attempts?: unknown; failure?: QaFailure
}
export type TraceIndex = {
  version?: number; lines?: string[]; records?: TraceRecord[]; truncated?: boolean; failure?: QaFailure
}

function errorText(r?: TraceRecord) {
  if (!r) return
  if (typeof r.error === 'string') return r.error
  return r.error?.message || r.error?.exception || r.exception
}

export function traceCalls(events: QaEvent[], running: boolean, index?: TraceIndex) {
  const calls = eventCalls(events, running)
  if (!index?.records) return [...calls, ...legacyCalls(index?.lines ?? [])]
  const grouped = new Map<string, TraceRecord[]>()
  for (const r of index.records) {
    if (!r.span) continue
    const group = grouped.get(r.span) ?? []
    group.push(r)
    grouped.set(r.span, group)
  }
  const pending = new Map<string, CallRow | null>()
  for (const c of calls) {
    if (c.span) pending.set(c.span, pending.has(c.span) ? null : c)
  }
  const rows: CallRow[] = []
  const matched = new Set<string>()
  for (const [span, group] of grouped) {
    const r = group.findLast(x => x.kind !== 'error') ?? group[0]
    const start = group[0]
    // 중복 ID는 어느 호출인지 단정하지 않는다.
    const match = pending.get(span)
    const name = r.name ?? r.stage ?? start.name ?? start.stage ?? match?.name ?? (span === 'turn' ? '질문 전체' : span)
    const kind = r.kind === 'model' ? '모델' : name === 'sh' ? '터미널' : isSubagent(name) ? '서브에이전트'
      : ['tool', 'step'].includes(r.kind) ? '도구' : '기타'
    const row: CallRow = {
      ...match, indexed: true, key: match?.key ?? 'span-' + span, span, parent: r.parent ?? start.parent ?? match?.parent, name, kind,
      status: r.status ?? match?.status ?? (r.phase === 'start' ? running ? 'running' : 'interrupted' : undefined),
      start: start.t ?? match?.start, seconds: r.seconds ?? match?.seconds, input: r.args ?? start.args ?? match?.input ?? (r.kind === 'step' && r.input && typeof r.input === 'object' && !('chars' in r.input || 'omitted' in r.input) ? r.input : undefined),
      raw: group, error: errorText(r) ?? errorText(group.findLast(x => x.kind === 'error')),
      truncated: group.some(x => !!x.truncated),
    }
    if (match) matched.add(match.key)
    rows.push(row)
  }
  return [...rows, ...calls.filter(c => !matched.has(c.key))]
}

// 병렬 호출은 시작 순서가 섞이므로 같은 부모의 작업을 묶는다. 잘린 기록은 독립 행으로 남긴다.
export function callTree(calls: CallRow[]) {
  const children = new Map<string, CallRow[]>()
  const spans = new Set(calls.map(c => c.span))
  const roots: CallRow[] = []
  for (const c of calls) {
    if (!c.parent || c.parent === 'turn' || !spans.has(c.parent)) roots.push(c)
    else {
      const group = children.get(c.parent) ?? []
      group.push(c)
      children.set(c.parent, group)
    }
  }
  const visited = new Set<string>()
  const rows: (CallRow & { depth: number; argument: string; preview: string })[] = []
  function visit(c: CallRow, depth: number) {
    if (visited.has(c.key)) return
    visited.add(c.key)
    const argument = c.kind === '모델' || c.kind === '기타' ? '' : coreArgument(c.name, c.input)
    const preview = argument.length > 60 ? argument.slice(0, 60) + '…' : argument
    rows.push({ ...c, depth, argument, preview })
    if (c.span) for (const child of children.get(c.span) ?? []) visit(child, Math.min(2, depth + 1))
  }
  for (const c of roots) visit(c, 0)
  for (const c of calls) visit(c, 0)
  return rows
}

export async function readSpan(id: number, span: string, signal: AbortSignal) {
  const value = await request<{ span: string; records: TraceRecord[] }>(
    '/qa/turns/' + id + '/trace/span?id=' + encodeURIComponent(span), undefined, signal)
  if (value.span !== span || !value.records.length || value.records.some(r => r.span !== span)) throw Error()
  return value.records
}

export function spanValues(records: TraceRecord[]) {
  const r = records.findLast(x => x.kind !== 'error') ?? records[0]
  const start = records[0]
  return {
    input: r.input ?? r.args ?? start.input ?? start.args ?? (r.span === 'turn' ? start : undefined),
    output: r.output ?? r.result ?? (r.kind === 'check' ? r.message : r.kind === 'end' ? r : undefined),
    truncated: records.some(x => !!x.truncated),
    error: errorText(r) ?? errorText(records.findLast(x => x.kind === 'error')),
  }
}

export function fullCall(row: CallRow, records: TraceRecord[]): CallRow {
  const r = records.findLast(x => x.kind !== 'error') ?? records[0]
  if (!r) return row
  const start = records[0]
  const seconds = r.seconds ?? row.seconds ?? (r.phase === 'end' && start.phase === 'start' && r.t != null && start.t != null ? r.t - start.t : undefined)
  const values = spanValues(records)
  return {
    ...row, ...values, detail: true, raw: records, input: values.input ?? row.input,
    timing: { started_at: r.started_at ?? start.started_at, ended_at: r.ended_at, attempts: r.attempts },
    status: r.status ?? row.status, seconds, error: values.error ?? row.error,
  }
}
