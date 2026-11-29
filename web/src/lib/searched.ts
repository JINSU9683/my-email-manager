/** 근거를 못 찾은 답 아래 "찾아본 조건"을 사람이 읽는 한 줄로 바꾼다(검색어 · 기간 · 사람 · 첨부 제외). */
export function searchedText(value: unknown): string {
  if (typeof value !== 'object' || value === null) return String(value)
  const c = value as {
    query?: unknown; date_from?: unknown; date_to?: unknown; people?: unknown
    sender?: unknown; recipient?: unknown; to?: unknown; in_attachments?: unknown
  }
  const parts = [typeof c.query === 'string' && c.query ? `"${c.query}"` : '검색어 없음']
  if (c.date_from || c.date_to) parts.push(`기간 ${c.date_from ?? '처음'} ~ ${c.date_to ?? '지금'}`)
  if (typeof c.sender === 'string' && c.sender) parts.push(`보낸 사람 ${c.sender}`)
  if (typeof c.recipient === 'string' && c.recipient) parts.push(`받는 사람·참조 ${c.recipient}`)
  if (typeof c.to === 'string' && c.to) parts.push(`To ${c.to}`)
  if (Array.isArray(c.people) && c.people.length) parts.push(`사람 ${c.people.join(', ')}`)
  if (c.in_attachments === false) parts.push('첨부 제외')
  return parts.join(' · ')
}

/** 찾아본 기간 중 가져오기 시작일보다 이른 부분이 있는가(그 메일은 숨겨져 근거가 될 수 없다). */
export function searchedBeforeStart(searched: unknown[] | undefined, startDate: string | null): boolean {
  if (!startDate || !searched) return false
  return searched.some((value) => {
    if (typeof value !== 'object' || value === null) return false
    const c = value as { date_from?: unknown; date_to?: unknown }
    if (!c.date_from && !c.date_to) return false
    return typeof c.date_from !== 'string' || c.date_from.slice(0, 10) < startDate
  })
}
