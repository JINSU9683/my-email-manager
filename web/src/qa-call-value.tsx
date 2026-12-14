import { useState } from 'react'
import './qa-call-value.css'

const labels: Record<string, string> = {
  sender_name: '보낸 사람', sender_address: '보낸 주소', source: '원천', quote: '근거 문장', quotes: '근거 목록',
  items: '항목', results: '검색 결과', mail_id: '메일 번호', date: '날짜', body: '본문', summary: '요약',
  total: '전체', id: '식별자', type: '유형', title: '제목', answer: '답변', description: '설명',
  messages: '대화 메시지', tools: '사용 가능한 도구', tool_calls: '도구 호출', args: '호출 인자',
  content: '내용', text: '본문', response: '응답', command: '명령어', commands: '명령 내역',
  task: '요청', query: '검색어', role: '역할', name: '이름', subject: '제목', sender: '보낸 사람',
  sources: '출처', status: '상태', error: '오류', exit_status: '종료 코드', total_lines: '전체 줄 수',
  thinking: '생각', stdout: '표준 출력', stderr: '표준 오류', max_tokens: '최대 토큰',
}
const roles: Record<string, string> = { human: '사용자', user: '사용자', system: '시스템', assistant: '모델', ai: '모델', tool: '도구' }
const label = (key: string) => Object.hasOwn(labels, key) ? labels[key] : key
const record = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v)

// 메일과 명령 출력은 신뢰하지 않는다. JSON 구조만 읽고 HTML이나 Markdown은 실행하지 않는다.
function parse(text: string): unknown {
  const trimmed = text.trim()
  if (!trimmed.startsWith('{') && !trimmed.startsWith('[')) return
  try { return JSON.parse(trimmed) } catch { return }
}

// 도구가 보내는 한 줄짜리 머리글과 일반 문장을 구분한다. 잘린 JSON은 원문으로 둔다.
type Part = { prefix?: string; data: unknown }
function splitResult(text: string): Part[] {
  const parts: Part[] = []
  let plain: string[] = []
  function flush() {
    if (plain.length) parts.push({ data: plain.join('\n') })
    plain = []
  }
  for (const line of text.split('\n')) {
    const header = /^\s*(\[\d+\](?:\s*\(머리글\))?)\s*(\{.*\})\s*$/.exec(line)
    const data = parse(header?.[2] ?? line)
    if (data === undefined) {
      plain.push(line)
      continue
    }
    flush()
    parts.push({ prefix: header?.[1], data })
  }
  if (!parts.length) return []
  flush()
  return parts
}

function Mixed({ parts, depth, field }: { parts: Part[]; depth: number; field: string }) {
  const [limit, setLimit] = useState(40)
  return <div className="qa-value-mixed">
    {parts.slice(0, limit).map(({ prefix, data }, i) => typeof data === 'string'
      ? <div key={i} className="qa-value-text">{data}</div>
      : <div key={i} className="qa-value-block">
          {prefix && <div className="qa-value-reference">근거 {prefix}</div>}
          <Value value={data} depth={depth + 1} field={field} />
        </div>)}
    {parts.length > limit && <button onClick={() => setLimit(limit + 40)}>더 보기 · {parts.length - limit}개 남음</button>}
  </div>
}

function Field({ name, value, depth }: { name: string; value: unknown; depth: number }) {
  const [expanded, setExpanded] = useState(false)
  const folded = name === 'tools' || name === 'additional_kwargs' || name === 'response_metadata' ||
    name === 'thinking' || (depth >= 5 && typeof value === 'object' && value !== null)
  const title = <>{label(name)}{label(name) !== name && <code>{name}</code>}
    {Array.isArray(value) && <span>{value.length}개</span>}</>
  const compact = typeof value !== 'object' && (typeof value !== 'string' ||
    (value.length < 96 && !value.includes('\n') && !/^\s*[[{]/.test(value)))
  const child = <Value value={value} depth={depth + 1} field={name} />
  return folded ? <details className="qa-value-field" onToggle={e => setExpanded(e.currentTarget.open)}>
    <summary>{title}</summary>{expanded && child}
  </details> : <div className="qa-value-field" data-compact={compact || undefined}><div className="qa-value-key">{title}</div>{child}</div>
}

function Items({ items, depth, field }: { items: unknown[]; depth: number; field: string }) {
  const [limit, setLimit] = useState(20)
  if (!items.length) return <span className="qa-value-empty">빈 목록</span>
  return <ol className="qa-value-list">
    {items.slice(0, limit).map((item, i) => {
      const role = record(item) && field === 'messages' ? String(item.role ?? item.type ?? '') : ''
      const title = role && Object.hasOwn(roles, role) ? roles[role] : role
      const message = role && record(item) && 'content' in item ? item : undefined
      return <li key={i}>
        <span className="qa-value-index">{i + 1}{title && ' · ' + title}</span>
        {message ? <>
          <Value value={message.content} depth={depth + 1} field="content" />
          {Array.isArray(message.tool_calls) && message.tool_calls.length > 0 &&
            <Field name="tool_calls" value={message.tool_calls} depth={depth} />}
          {message.name != null && <Field name="name" value={message.name} depth={depth} />}
        </> : <Value value={item} depth={depth + 1} field={field} />}
      </li>
    })}
    {items.length > limit && <li><button onClick={() => setLimit(limit + 20)}>더 보기 · {items.length - limit}개 남음</button></li>}
  </ol>
}

function Value({ value, depth, field }: { value: unknown; depth: number; field: string }) {
  if (depth > 12) return <span className="qa-value-empty">더 깊은 구조는 원본 탭에서 확인하세요.</span>
  if (Array.isArray(value)) return <Items items={value} depth={depth} field={field} />
  if (record(value)) {
    const entries = Object.entries(value)
    if (!entries.length) return <span className="qa-value-empty">빈 객체</span>
    return <div className="qa-value-fields">{entries.map(([name, v]) =>
      <Field key={name} name={name} value={v} depth={depth} />)}</div>
  }
  if (typeof value === 'string') {
    const parsed = parse(value)
    if (parsed !== undefined) return <Value value={parsed} depth={depth + 1} field={field} />
    // 도구 응답은 자료 안내문 뒤에 JSON이 오거나 줄마다 별개의 JSON을 담기도 한다.
    if (value.includes('{') || value.includes('[')) {
      const newline = value.indexOf('\n')
      if (newline > 0) {
        const rest = parse(value.slice(newline + 1))
        if (rest !== undefined && !parse(value.slice(0, newline)) && !/^\s*\[\d+\]/.test(value))
          return <><div className="qa-value-note">{value.slice(0, newline)}</div><Value value={rest} depth={depth + 1} field={field} /></>
      }
      const parts = splitResult(value)
      if (parts.length) return <Mixed parts={parts} field={field} depth={depth} />
    }
    if (!value) return <span className="qa-value-empty">빈 문자열</span>
  }
  return <div className="qa-value-text" data-field={field}>{String(value)}</div>
}

export function CallValue({ value }: { value: unknown }) {
  return <div className="qa-value" tabIndex={0}><Value value={value} depth={0} field="" /></div>
}
