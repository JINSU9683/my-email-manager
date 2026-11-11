export class HttpError extends Error {
  readonly status: number
  constructor(status: number, message: string) { super(message); this.status = status }
}

export async function request<T>(url: string, body?: unknown, signal?: AbortSignal, method = 'POST'): Promise<T> {
  const response = await fetch(`/api${url}`, body === undefined ? { signal } : {
    method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal,
  })
  let data: T & { detail?: unknown }
  try { data = await response.json() as T & { detail?: unknown } }
  catch { throw new HttpError(response.status, '서버 응답을 읽지 못했습니다.') }
  if (!response.ok) throw new HttpError(response.status, typeof data.detail === 'string' ? data.detail : '입력과 서버 연결을 확인하세요.')
  return data
}
