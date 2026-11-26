/** 근거를 못 찾은 답 아래 "찾아본 조건"을 사람이 읽는 한 줄로 바꾼다(검색어 · 기간 · 사람 · 첨부 제외). */
export function searchedText(value: unknown): string {
  if (typeof value !== 'object' || value === null) return String(value)
  const c = value as { query?: unknown; date_from?: unknown; date_to?: unknown; people?: unknown; in_attachments?: unknown }
  const parts = [typeof c.query === 'string' && c.query ? `"${c.query}"` : '검색어 없음']
  if (c.date_from || c.date_to) parts.push(`기간 ${c.date_from ?? '처음'} ~ ${c.date_to ?? '지금'}`)
  if (Array.isArray(c.people) && c.people.length) parts.push(`사람 ${c.people.join(', ')}`)
  if (c.in_attachments === false) parts.push('첨부 제외')
  return parts.join(' · ')
}
