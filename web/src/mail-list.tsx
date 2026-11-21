import type { ReactNode } from 'react'

type Props = {
  sender?: string
  senderTitle?: string
  subject: string | null
  date: string | null
  preview?: ReactNode
  previewTitle?: string
  hasAttachments?: boolean
  fallback?: boolean
  details?: ReactNode
  className?: string
}

export function MailDate({ date, className, showTime = false }: { date: string | null; className?: string; showTime?: boolean }) {
  const stamp = date ? new Date(date) : null
  const valid = stamp !== null && Number.isFinite(stamp.getTime())
  const day = valid ? `${stamp.getFullYear()}-${String(stamp.getMonth() + 1).padStart(2, '0')}-${String(stamp.getDate()).padStart(2, '0')}` : '날짜 없음'
  const label = valid && showTime
    ? `${day} ${stamp.toLocaleTimeString('ko-KR', { hour: '2-digit', minute: '2-digit', hour12: false })}`
    : day
  return <time className={className} dateTime={valid ? date ?? undefined : undefined} title={valid ? stamp.toLocaleString('ko-KR') : '날짜 없음'}>{label}</time>
}

export function MailListContent({ sender, senderTitle, subject, date, preview, previewTitle, hasAttachments, fallback, details, className = '' }: Props) {
  const subjectLabel = subject || '(제목 없음)'

  return <div className={`mail-list-content ${className}`}>
    {sender !== undefined && <span className="mail-list-sender" title={senderTitle || sender}>{sender || '(보낸 사람 없음)'}</span>}
    {(sender !== undefined || hasAttachments) && <span className="mail-list-icons">{hasAttachments && <svg role="img" aria-label="첨부 있음" viewBox="0 0 16 20" fill="none" stroke="currentColor" strokeWidth="1.2" focusable="false"><path d="M11 6v8a4 4 0 0 1-8 0V5a3 3 0 0 1 6 0v9a1.5 1.5 0 0 1-3 0V6" /></svg>}</span>}
    <h3 className="mail-list-subject mailbox-subject" title={subjectLabel}>{subjectLabel}</h3>
    <MailDate className="mail-list-date" date={date} />
    <span className={`mail-list-preview${fallback ? ' muted' : ''}`} title={previewTitle ?? (typeof preview === 'string' ? preview : undefined)}>{preview || '\u00a0'}</span>
    {details && <div className="mail-list-details">{details}</div>}
  </div>
}
