/** 시간 막대의 칸 나누기(사람 탭·스레드 카드 공통). 화면 요소는 time-strip.tsx에 있다. */

/** 막대 하나. count는 진한 부분, extra는 그 위에 옅게 쌓는 부분(예: 카드를 만든 뒤 온 메일). */
export type TimeBucket = { key: string; count: number; extra?: number; title: string }
export type TimeTick = { index: number; text: string }
export type TimeEra = { from: number; to: number; label: string; title: string }

/** 처음·끝 눈금과, 그 사이 경계 눈금(양끝과 너무 가까우면 뺀다). */
export function edgeTicks(count: number, first: string, lastText: string, marks: TimeTick[]): TimeTick[] {
  const near = Math.max(2, Math.round(count / 8))
  const middle = marks.filter((m) => m.index > near && m.index < count - 1 - near)
  return [{ index: 0, text: first }, ...middle, ...(count > 1 ? [{ index: count - 1, text: lastText }] : [])]
}

export function monthRange(start: string, end: string): string[] {
  const a = /^(\d{4})-(\d{2})/.exec(start)
  const b = /^(\d{4})-(\d{2})/.exec(end)
  if (!a || !b) return []
  const out: string[] = []
  let y = Number(a[1])
  let mo = Number(a[2])
  const last = Number(b[1]) * 12 + Number(b[2])
  while (y * 12 + mo <= last && out.length < 240) {
    out.push(`${y}-${String(mo).padStart(2, '0')}`)
    mo += 1
    if (mo > 12) {
      mo = 1
      y += 1
    }
  }
  return out
}

export function spokenMonth(value: string): string {
  const m = /^(\d{4})-(\d{2})/.exec(value)
  return m ? `${m[1]}년 ${Number(m[2])}월` : value
}

const DAY = 86_400_000

function localDay(date: Date): Date {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate())
}

function md(date: Date): string {
  return `${date.getMonth() + 1}월 ${date.getDate()}일`
}

export type TimeUnit = 'day' | 'week' | 'month'

/**
 * 시각 목록을 기간 길이에 맞는 칸(하루·한 주·한 달)으로 나눈다.
 * 한 달 이내는 하루, 약 7달 이내는 한 주(월요일 시작), 그보다 길면 한 달이다.
 */
export function bucketTimes(
  times: { at: string; extra: boolean; ref: number }[],
): { unit: TimeUnit; buckets: (TimeBucket & { ref: number | null })[]; ticks: TimeTick[] } | null {
  const valid = times
    .map((t) => ({ ...t, date: new Date(t.at) }))
    .filter((t) => !Number.isNaN(t.date.getTime()))
    .sort((a, b) => a.date.getTime() - b.date.getTime())
  if (valid.length === 0) return null
  const first = localDay(valid[0].date)
  const lastDay = localDay(valid[valid.length - 1].date)
  const span = Math.round((lastDay.getTime() - first.getTime()) / DAY)
  const unit: TimeUnit = span <= 31 ? 'day' : span <= 210 ? 'week' : 'month'

  const starts: Date[] = []
  if (unit === 'day') {
    for (let d = first; d <= lastDay; d = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1)) starts.push(d)
  } else if (unit === 'week') {
    const monday = new Date(first.getFullYear(), first.getMonth(), first.getDate() - ((first.getDay() + 6) % 7))
    for (let d = monday; d <= lastDay; d = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 7)) starts.push(d)
  } else {
    for (let d = new Date(first.getFullYear(), first.getMonth(), 1); d <= lastDay; d = new Date(d.getFullYear(), d.getMonth() + 1, 1)) {
      starts.push(d)
    }
  }
  const indexOf = (date: Date) => {
    let lo = 0
    for (let i = 0; i < starts.length; i += 1) if (starts[i] <= date) lo = i
    return lo
  }
  const counts = starts.map(() => ({ count: 0, extra: 0, ref: null as number | null }))
  for (const t of valid) {
    const slot = counts[indexOf(t.date)]
    if (t.extra) slot.extra += 1
    else slot.count += 1
    if (slot.ref === null) slot.ref = t.ref
  }
  const name = (d: Date) =>
    unit === 'day' ? md(d) : unit === 'week' ? `${md(d)}부터 한 주` : `${d.getFullYear()}년 ${d.getMonth() + 1}월`
  const buckets = starts.map((d, i) => {
    const c = counts[i]
    const tail = c.extra ? `, 카드 이후 ${c.extra}통` : ''
    return { key: String(d.getTime()), count: c.count, extra: c.extra, ref: c.ref, title: `${name(d)} 메일 ${c.count + c.extra}통${tail}` }
  })
  const marks: TimeTick[] = []
  starts.forEach((d, i) => {
    if (i === 0) return
    if (unit === 'month' ? d.getMonth() === 0 : d.getDate() <= (unit === 'week' ? 7 : 1)) {
      marks.push({ index: i, text: unit === 'month' ? String(d.getFullYear()) : `${d.getMonth() + 1}월` })
    }
  })
  const label = (d: Date) => (unit === 'month' ? `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}` : md(d))
  // 하루·한 주 칸은 실제 첫날·마지막 날을, 한 달 칸은 년-월을 양끝에 적는다.
  const firstText = unit === 'month' ? label(starts[0]) : md(first)
  const lastText = unit === 'month' ? label(starts[starts.length - 1]) : md(lastDay)
  const ticks = edgeTicks(starts.length, firstText, lastText, marks)
  return { unit, buckets, ticks }
}
