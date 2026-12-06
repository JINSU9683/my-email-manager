export class HttpError extends Error {
  readonly status: number
  constructor(status: number, message: string) { super(message); this.status = status }
}

type FieldError = { loc?: unknown[]; msg?: string; type?: string }
const FIELDS: Record<string, string> = { name: '이름', base_url: '주소', model: '모델', kind: '방식', endpoint: '연결', api_key: 'API 키', rpm: '분당 요청 수', max_calls: '메인 에이전트 호출 상한', time_limit_s: '시간 상한', names: '사용자 이름', addresses: '이메일 주소', tool_mode: '도구 호출 방식', effort: '추론 수준', max_tokens: '출력 최대 토큰', num_ctx: '문맥 길이', auto_compact_pct: '자동 압축 시점(%)', max_concurrent: '동시 실행 수' }

// FastAPI 입력 검사(422)는 칸별 오류 목록을 준다. 거부된 칸과 이유를 그대로 보인다.
function errorMessage(status: number, detail: unknown, url = ''): string {
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail) && detail.length) {
    return (detail as FieldError[]).map(e => {
      const path = (e.loc ?? []).filter(part => part !== 'body')
      const key = String([...path].reverse().find(part => typeof part === 'string') ?? '')
      const index = path.find(part => typeof part === 'number')
      const field = `${FIELDS[key] ?? key}${typeof index === 'number' ? ` ${index + 1}` : ''}`
      if (key === 'max_calls') return `${field}: 2~20 사이의 정수를 입력하세요`
      if (key === 'time_limit_s') return `${field}: 20~600 사이의 정수를 입력하세요`
      if (key === 'auto_compact_pct') return `${field}: 1~100 사이의 정수를 입력하세요`
      if (key === 'max_concurrent') return `${field}: 1~8 사이의 정수를 입력하세요`
      if (key === 'names' || key === 'addresses') {
        if (e.type === 'too_long') return `${field}: 최대 ${key === 'names' ? 10 : 20}개까지 입력하세요`
        if (key === 'addresses' && e.type === 'string_pattern_mismatch') return `${field}: 이메일 주소 형식을 확인하세요(예: name@company.com)`
        return `${field}: ${key === 'names' ? '1~100' : '3~254'}자의 ${key === 'names' ? '이름' : '이메일 주소'}를 입력하세요`
      }
      if (key === 'rpm') return '분당 요청 수: 1~10000 사이의 정수를 입력하거나 비워 두세요'
      // 칸마다 허용 범위를 알린다(2026-11-26 e2e: "입력 형식을 확인하세요"만 보였다).
      if (key === 'parallel') return '동시 처리 수: 1~16 사이의 정수를 입력하세요'
      if (key === 'required_gb') return '필요 GB: 0~128 사이의 수를 입력하세요'
      if (key === 'thinking_budget') return '생각 한도: 128~131072 사이의 정수를 입력하거나 비워 두세요'
      if (url === '/settings/interpretation-window' || url === '/settings/interpretation-schedule') {
        const day = path.includes('weekday') ? '평일' : path.includes('weekend') ? '주말' : 'AI 정리'
        return `${day} 시간대의 시작과 끝을 서로 다른 00:00~23:59 시각으로 입력하세요`
      }
      if (key === 'name' && e.type === 'string_pattern_mismatch') return '이름: 글자·숫자·_·-만 64자까지 쓸 수 있습니다(공백·점·콜론·슬래시 불가)'
      return field ? `${field}: ${e.msg ?? '형식이 맞지 않습니다'}` : (e.msg ?? '형식이 맞지 않습니다')
    }).join(' / ')
  }
  return `요청이 거부되었습니다(HTTP ${status}).`
}

// 설정 파일만으로 정해지는 읽기(모델·단계·도구 목록 등). 탭을 옮길 때마다 다시 받지 않는다.
// 상태 확인(/health)이 알려 주는 설정 버전이 바뀌거나(파일을 직접 고친 경우 포함),
// 이 화면에서 무엇이든 고치는 요청이 나가면 모두 버린다.
const kept = new Map<string, Promise<unknown>>()
let configVersion: string | undefined

export function noteConfigVersion(version: string | undefined) {
  if (!version) return
  if (configVersion !== undefined && configVersion !== version) kept.clear()
  configVersion = version
}

export function cachedRequest<T>(url: string): Promise<T> {
  let value = kept.get(url)
  if (!value) {
    value = request<T>(url, undefined, undefined, 'GET')
    kept.set(url, value)
    value.catch(() => { if (kept.get(url) === value) kept.delete(url) })
  }
  return value as Promise<T>
}

export async function request<T>(url: string, body?: unknown, signal?: AbortSignal, method = 'POST'): Promise<T> {
  const changes = method !== 'GET' && !(body === undefined && method === 'POST')
  if (changes) kept.clear()
  try { return await send<T>(url, body, signal, method) }
  // 고치는 동안 받아 둔 옛 값도 버린다.
  finally { if (changes) kept.clear() }
}

async function send<T>(url: string, body: unknown, signal: AbortSignal | undefined, method: string): Promise<T> {
  const response = await fetch(`/api${url}`, body === undefined && method === 'POST' ? { signal } : {
    method, headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body), signal,
  })
  let data: T & { detail?: unknown }
  try { data = await response.json() as T & { detail?: unknown } }
  catch { throw new HttpError(response.status, '서버 응답을 읽지 못했습니다.') }
  if (!response.ok) throw new HttpError(response.status, errorMessage(response.status, data.detail, url))
  return data
}
