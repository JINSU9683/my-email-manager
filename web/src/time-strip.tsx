import type { CSSProperties } from 'react'
import type { TimeBucket, TimeEra, TimeTick } from './lib/time-buckets.ts'
import './time-strip.css'

/** 시간 막대: 칸마다 막대 하나, 그 아래 구간 띠(선택), 그 아래 눈금. 사람 탭과 스레드 카드가 함께 쓴다. */
export function TimeStrip({
  buckets,
  ticks,
  eras = [],
  label,
  caption,
  onPick,
}: {
  buckets: TimeBucket[]
  ticks: TimeTick[]
  eras?: TimeEra[]
  label: string
  caption: string
  onPick?: (bucket: TimeBucket) => void
}) {
  const max = Math.max(1, ...buckets.map((b) => b.count + (b.extra ?? 0)))
  const last = buckets.length - 1
  return (
    <figure className="time-strip" style={{ '--slots': buckets.length } as CSSProperties}>
      <div className="time-strip-bars" role={onPick ? 'group' : 'img'} aria-label={label}>
        {buckets.map((b, i) => {
          const total = b.count + (b.extra ?? 0)
          const style = {
            '--h': total / max,
            '--part': total ? b.count / total : 1,
            '--i': Math.min(i, 40),
          } as CSSProperties
          const cls = total ? 'time-strip-bar' : 'time-strip-bar empty'
          return onPick && total ? (
            <button key={b.key} type="button" className={cls} style={style} title={b.title} aria-label={b.title} onClick={() => onPick(b)} />
          ) : (
            <span key={b.key} className={cls} style={style} title={b.title} />
          )
        })}
      </div>
      {eras.length > 0 && (
        <div className="time-strip-eras" aria-hidden="true">
          {eras.map((e, idx) => (
            <span key={`${e.from}-${idx}`} className="time-strip-era" style={{ gridColumn: `${e.from + 1} / ${Math.max(e.from, e.to) + 2}` }} title={e.title}>
              {e.label}
            </span>
          ))}
        </div>
      )}
      <div className="time-strip-ticks" aria-hidden="true">
        {ticks.map((t) => (
          <span
            key={t.index}
            className={t.index === last && last > 0 ? 'time-strip-tick last' : 'time-strip-tick'}
            style={{ gridColumn: `${t.index + 1}` }}
          >
            {t.text}
          </span>
        ))}
      </div>
      <figcaption>{caption}</figcaption>
    </figure>
  )
}
