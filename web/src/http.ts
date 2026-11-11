export async function request<T>(url: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(`/api${url}`, body === undefined ? { signal } : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal,
  })
  const data = await response.json() as T & { detail?: unknown }
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '입력과 서버 연결을 확인하세요.')
  return data
}
