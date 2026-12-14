import { useEffect, useRef, useState } from 'react'
import { request } from './http.ts'
import { MailListContent } from './mail-list.tsx'

type Person = { kind: string; name: string | null; address: string | null }
type Attachment = {
  id: number; filename: string; size: number; mime: string; inline: boolean
  blob_hash: string | null
  summary?: string | null
  url: string; text_url: string | null; open_url: string | null
  is_archive?: boolean; archive_status?: string | null; archive_member_count?: number; skipped?: boolean
}
type ArchiveMember = { ordinal: number; path: string; size: number | null; status: string; has_text: boolean }
type Copy = { source: string | null; folder: string | null; status: string }
type QuotedBy = { id: number; subject: string; sender_name: string | null; sender_address: string | null; sent_at: string | null; copies: Copy[] }
type ThreadMail = { id: number; subject: string; sender_name: string | null; sender_address: string | null; sent_at: string | null; preview: string | null; restored: boolean; has_attachments: boolean; normalized: boolean; status: string | null; outside?: boolean }
type Mail = {
  id: number; subject: string; sender_name: string | null; sender_address: string | null
  sent_at: string | null; received_at: string | null; restored: boolean; status: string | null
  recipients: Person[]; categories: string[]; copies: Copy[]; quoted_by: QuotedBy[]
  attachments: Attachment[]; thread: ThreadMail[]; body_url: string; external_images: number; external_allowed: boolean
  summary: string | null; interpretation_url: string | null; outside?: boolean
}
type Evidence = { text: string; part: string; attachment_id: number | null; blob_hash: string | null }
type ViewerHighlight = { text: string; fallback?: string; attachmentId?: number | null; blobHash?: string | null }
const SANDBOX = 'allow-same-origin allow-popups allow-popups-to-escape-sandbox'
const STATES: Record<string, string> = { indexed: '등재', record_only: '기록 전용', excluded: '제외', pending: '판정 대기' }
const COPY_STATES: Record<string, string> = { present: '', removed_from_mailbox: '메일함에서 사라짐', outside_offline_window: '오프라인 기간 밖', source_unregistered: '가져올 곳 등록 해제' }
const ARCHIVE_STATUS: Record<string, string> = { skipped: '색인에서 뺀 형식', encrypted: '암호 걸림', too_large: '너무 큼', failed: '열지 못함', not_selected: '압축 안 처리 수 넘음', nested: '안의 압축' }
const UNDOWNLOADABLE_MEMBER = new Set(['encrypted', 'too_large', 'failed', 'nested'])
const date = (value: string | null) => value ? new Date(value).toLocaleString('ko-KR') : '알 수 없음'
const person = (name: string | null, address: string | null) => name && address ? `${name} <${address}>` : name || address || '알 수 없음'
const size = (bytes: number) => bytes >= 1048576 ? `${(bytes / 1048576).toFixed(1)} MB` : bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${bytes} B`

function Recipients({ title, people }: { title: string; people: Person[] }) {
  if (!people.length) return null
  const text = people.map(p => person(p.name, p.address)).join(', ')
  return people.length > 10 ? <details><summary>{title} {people.length}명 · {people.slice(0, 2).map(p => person(p.name, p.address)).join(', ')}…</summary><p>{text}</p></details> : <p><strong>{title}</strong> {text}</p>
}

function highlightText(document: Document, chunk: string, minimumLength = 3): boolean {
  document.querySelectorAll('mark[data-evidence]').forEach(mark => mark.replaceWith(...mark.childNodes))
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
  const positions: { node: Text; offset: number }[] = []
  let compact = ''
  while (walker.nextNode()) {
    const node = walker.currentNode as Text
    if (node.parentElement?.closest('style,script')) continue
    for (let i = 0; i < node.length; i++) {
      if (/\s/u.test(node.data[i])) continue
      compact += node.data[i]
      positions.push({ node, offset: i })
    }
  }
  const sentences = chunk.split(/(?<=[.!?。])\s+|\n+|\|/u).map(s => s.trim()).filter(Boolean)
  const candidates = [chunk, sentences.slice(0, 3).join(' '), ...sentences.sort((a, b) => b.length - a.length)]
  for (const candidate of candidates) {
    const needle = candidate.replace(/\s/gu, '')
    if (needle.length < minimumLength) continue
    const start = compact.indexOf(needle)
    if (start < 0) continue
    const slices = new Map<Text, { start: number; end: number }>()
    for (let i = start; i < start + needle.length; i++) {
      const p = positions[i]
      const slice = slices.get(p.node)
      slices.set(p.node, { start: slice?.start ?? p.offset, end: p.offset + 1 })
    }
    let first: HTMLElement | null = null
    for (const [node, slice] of slices) {
      const range = document.createRange()
      range.setStart(node, slice.start)
      range.setEnd(node, slice.end)
      const mark = document.createElement('mark')
      mark.dataset.evidence = 'true'
      mark.style.backgroundColor = '#fde68a'
      range.surroundContents(mark)
      first ??= mark
    }
    first?.scrollIntoView({ block: 'center' })
    return true
  }
  return false
}

function chipIcon(file: Attachment) {
  if (file.mime.startsWith('image/')) return <img className="chip-thumb" src={file.url} alt="" loading="lazy" />
  const ext = (file.filename.split('.').pop() ?? '').slice(0, 4).toUpperCase() || 'FILE'
  return <span className={`chip-icon chip-${ext.toLowerCase()}`} aria-hidden="true">{ext}</span>
}

function fragmentHighlight(): ViewerHighlight | null {
  const params = new URLSearchParams(window.location.hash.slice(1))
  return params.has('find') ? {
    text: params.get('find') ?? '',
    fallback: params.get('fallback') ?? undefined,
    blobHash: params.get('file'),
  } : null
}

type ViewerProps = { mailId: number; attachmentId?: number; embedded?: boolean; highlight?: ViewerHighlight; onSelect?: (id: number) => void; onBack?: () => void }

export function MailViewer(props: ViewerProps) {
  return <ViewerContent key={`${props.mailId}/${props.attachmentId ?? ''}`} {...props} />
}

export function ViewerContent({ mailId, attachmentId, embedded, highlight, onSelect, onBack }: ViewerProps) {
  const Main = embedded ? 'div' : 'main'
  const [mail, setMail] = useState<Mail | null>(null)
  const [error, setError] = useState('')
  const [showExternal, setExternal] = useState(false)
  const external = showExternal || !!mail?.external_allowed
  const [preview, setPreview] = useState<{ file: Attachment; evidence: ViewerHighlight | Evidence | null } | null>(null)
  const [evidence, setEvidence] = useState<Evidence | null>(null)
  const [fragment, setFragment] = useState(fragmentHighlight)
  const [dismissedEvidence, setDismissedEvidence] = useState<ViewerHighlight | Evidence | null>(null)
  const [notice, setNotice] = useState('')
  const [loaded, setLoaded] = useState(0)
  const [archiveMembers, setArchiveMembers] = useState<Record<number, ArchiveMember[] | 'loading' | string>>({})
  const [openArchives, setOpenArchives] = useState<Record<number, boolean>>({})
  const [memberPreview, setMemberPreview] = useState<{ title: string; text: string } | null>(null)
  const iframe = useRef<HTMLIFrameElement>(null)
  const attachments = useRef<HTMLDivElement>(null)
  const api = `/mails/${mailId}${attachmentId === undefined ? '' : `/attachments/${attachmentId}/mail`}`
  const chunk = new URLSearchParams(window.location.search).get('chunk')
  const target = highlight ?? (embedded ? null : fragment)
  const currentEvidence = target ?? evidence
  const fileId = target ? target.attachmentId : evidence?.attachment_id
  const fileHash = target ? target.blobHash : evidence?.blob_hash
  const fileEvidence = target ? fileId != null || !!fileHash : !!evidence && evidence.part !== 'mail_body'
  const evidenceFile = fileEvidence ? mail?.attachments.find(a => a.id === fileId || (!!fileHash && a.blob_hash === fileHash)) : undefined
  const selectedPreview = (preview?.evidence === currentEvidence ? preview.file : null)
    ?? (currentEvidence !== dismissedEvidence ? evidenceFile : null)
  const files = mail?.attachments.filter(a => !a.inline || a.summary || a.id === evidenceFile?.id) ?? []
  const thread = mail?.thread.filter(item => !embedded || (item.normalized && ['indexed', 'record_only'].includes(item.status ?? ''))) ?? []
  const standaloneParams = target ? new URLSearchParams({
    find: target.text,
    ...(target.fallback ? { fallback: target.fallback } : {}),
    ...(target.blobHash ? { file: target.blobHash } : evidenceFile?.blob_hash ? { file: evidenceFile.blob_hash } : {}),
  }) : null
  const standaloneUrl = `/mail/${mailId}${standaloneParams ? `#${standaloneParams}` : ''}`

  const toggleArchive = async (aid: number) => {
    const nextOpen = !openArchives[aid]
    setOpenArchives(prev => ({ ...prev, [aid]: nextOpen }))
    if (nextOpen && archiveMembers[aid] === undefined) {
      setArchiveMembers(prev => ({ ...prev, [aid]: 'loading' }))
      try {
        const items = await request<ArchiveMember[]>(`/mails/${mailId}/attachments/${aid}/members`, undefined, undefined, 'GET')
        setArchiveMembers(prev => ({ ...prev, [aid]: items }))
      } catch (e) {
        setArchiveMembers(prev => ({ ...prev, [aid]: String(e) }))
      }
    }
  }

  const openMemberText = async (aid: number, member: ArchiveMember) => {
    try {
      const response = await fetch(`/api/mails/${mailId}/attachments/${aid}/members/${member.ordinal}/text`)
      const text = await response.text()
      setMemberPreview({ title: member.path, text: response.ok ? text : '글자를 읽지 못했습니다.' })
    } catch (e) {
      setMemberPreview({ title: member.path, text: String(e) })
    }
  }

  useEffect(() => {
    if (embedded) return
    const sync = () => setFragment(fragmentHighlight())
    window.addEventListener('hashchange', sync)
    return () => window.removeEventListener('hashchange', sync)
  }, [embedded])

  useEffect(() => {
    let live = true
    void request<Mail>(api).then(value => { if (live) setMail(value) }).catch(e => { if (live) setError(String(e)) })
    if (chunk && attachmentId === undefined) void request<Evidence>(`/mails/${mailId}/evidence?chunk=${encodeURIComponent(chunk)}`)
      .then(value => { if (live) setEvidence(value) }).catch(() => { if (live) setNotice('근거 위치를 찾을 수 없어 원본 메일을 엽니다.') })
    return () => { live = false }
  }, [api, mailId, attachmentId, chunk])

  // 본문 높이에 맞춰 iframe을 늘린다(Outlook처럼 본문 전체가 한 화면 흐름에 보이게). 이미지가 늦게 와도 따라간다.
  useEffect(() => {
    const frame = iframe.current
    const doc = frame?.contentDocument
    if (!loaded || !frame || !doc?.documentElement) return
    // 짧은 메일 아래에 빈 칸이 크게 남아 같은 스레드가 밀려나지 않게 최소 높이는 낮게 두고,
    // 문서 전체(늘 iframe 높이 이상)가 아니라 본문 내용의 끝으로 잰다. 그래야 줄어들 수도 있다.
    const fit = () => {
      const body = doc.body
      const content = body
        ? Math.ceil(
            // 근거 강조가 본문 안을 스크롤해도 높이가 줄지 않게 스크롤 위치를 더해 잰다.
            body.getBoundingClientRect().bottom + (doc.defaultView?.scrollY ?? 0) + parseFloat(getComputedStyle(body).marginBottom || '0'),
          )
        : doc.documentElement.scrollHeight
      frame.style.height = `${Math.max(160, content + 2)}px`
    }
    fit()
    const observer = new ResizeObserver(fit)
    observer.observe(doc.body ?? doc.documentElement)
    return () => observer.disconnect()
  }, [loaded])

  useEffect(() => {
    if (!mail) return
    const doc = loaded ? iframe.current?.contentDocument : null
    // 같은 메일에서 출처를 바꾸거나 강조를 지우면 이전 표시도 함께 지운다.
    doc?.querySelectorAll('mark[data-evidence]').forEach(mark => mark.replaceWith(...mark.childNodes))
    if (fileEvidence) {
      const file = evidenceFile
      if (file) {
        const element = attachments.current?.querySelector(`[data-attachment="${file.id}"]`)
        element?.scrollIntoView({ block: 'center' })
      }
    } else if (doc && currentEvidence) {
      if (!highlightText(doc, currentEvidence.text, target ? 1 : 3) && target?.fallback) highlightText(doc, target.fallback, 1)
    }
  }, [currentEvidence, target, mail, loaded, evidenceFile, fileEvidence])

  return <div className={embedded ? 'viewer-embedded' : 'shell'}>
    {!embedded && <header className="topbar"><h1><a href="/">이메일 매니저</a></h1><span>메일 보기</span></header>}
    {embedded && <div className="actions reading-actions"><button className="mailbox-back" onClick={onBack}>목록으로</button><a href={standaloneUrl} target="_blank" rel="noopener noreferrer">따로 열기</a></div>}
    <Main className="viewer-main">
    {error ? <p role="alert" className="error">{error}</p> : !mail ? <p className="muted">메일을 불러오고 있습니다.</p> : <>
      <header className="card mail-header">
        <h2>{mail.subject}</h2>
        <p><strong>보낸 사람</strong> {person(mail.sender_name, mail.sender_address)}</p>
        <Recipients title="받는 사람" people={mail.recipients.filter(p => p.kind === 'to')} />
        <Recipients title="참조" people={mail.recipients.filter(p => p.kind === 'cc')} />
        <p className="date">보낸 시각 {date(mail.sent_at)} · 받은 시각 {date(mail.received_at)}</p>
        <p>{STATES[mail.status ?? 'pending'] ?? mail.status}{mail.categories.length > 0 && ` · 범주: ${mail.categories.join(', ')}`}</p>
        {mail.copies.map((copy, i) => <p key={i} className="muted">{copy.source} / {copy.folder} {COPY_STATES[copy.status] && `· ${COPY_STATES[copy.status]}`}</p>)}
        {mail.outside && <p className="hint" role="note">가져오기 시작일 전 메일이라 검색·질문·메일함에서 숨깁니다. 설정 → 일반에서 시작일을 앞당기면 다시 보입니다.</p>}
        {mail.restored && <section className="quoted-by" aria-label="인용한 메일">
          <p className="hint">원본 없음(인용에서 복원) · 아래 메일의 인용에서 읽었습니다. Outlook에서는 이 메일들로 찾아보세요.</p>
          {mail.quoted_by.length ? <ol>{mail.quoted_by.map(q => <li key={q.id}>
            <a href={`/mail/${q.id}`} onClick={onSelect ? e => { e.preventDefault(); onSelect(q.id) } : undefined}>
              <MailListContent sender={q.sender_name || q.sender_address || '알 수 없음'} senderTitle={person(q.sender_name, q.sender_address)}
                subject={q.subject} date={q.sent_at}
                preview={q.copies.length ? q.copies.map(c => `${c.source ?? '가져올 곳 없음'} / ${c.folder ?? '폴더 없음'}${COPY_STATES[c.status] ? ` (${COPY_STATES[c.status]})` : ''}`).join(', ') : 'Outlook 위치 기록 없음'} />
            </a>
          </li>)}</ol> : <p className="muted">이 인용을 담은 메일을 찾을 수 없습니다.</p>}
        </section>}
        {mail.summary && <details className="ai-summary"><summary>AI 요약</summary><p>{mail.summary}</p>{mail.interpretation_url && <a href={mail.interpretation_url} target="_blank" rel="noopener noreferrer">메일 AI 정리 문서</a>}</details>}
        {!mail.summary && mail.interpretation_url && <a href={mail.interpretation_url} target="_blank" rel="noopener noreferrer">메일 AI 정리 문서</a>}
        {mail.external_images > 0 && <p className="hint">외부 이미지 {mail.external_images}개 {external ? '표시 중' : '차단됨'}{!external && <> · <button type="button" onClick={() => setExternal(true)}>표시</button></>}</p>}
        {notice && <p role="status" className="hint">{notice}</p>}
      </header>
      <div className="viewer-columns"><section className="mail-content">
        {files.length > 0 && <section className="attachment-bar" ref={attachments} aria-label={`첨부 ${files.length}개`}>
          <ul className="attachment-chips">{files.map(file => {
            const previewable = file.mime.startsWith('image/') || file.mime === 'application/pdf'
            return <li key={file.id} data-attachment={file.id} className={[file.id === evidenceFile?.id ? 'evidence-file' : '', file.summary ? 'has-summary' : ''].filter(Boolean).join(' ')}>
              {file.open_url ? <a className="chip-main" href={file.open_url} aria-label={`${file.filename} 메일 열기`}>{chipIcon(file)}<span><strong>{file.filename}</strong><small>{size(file.size)}</small></span></a>
                : previewable ? <button type="button" className="chip-main" onClick={() => setPreview({ file, evidence: currentEvidence })} aria-label={`${file.filename} 미리보기`}>{chipIcon(file)}<span><strong>{file.filename}</strong><small>{size(file.size)}</small></span></button>
                : <a className="chip-main" href={file.url} download={file.filename} aria-label={`${file.filename} 내려받기`}>{chipIcon(file)}<span><strong>{file.filename}</strong><small>{size(file.size)}</small></span></a>}
              {file.summary && <span className="image-summary" title={file.summary}>{file.summary}</span>}
              <span className="chip-actions">
                {(file.open_url || previewable) && <a href={file.url} download={file.filename}>내려받기</a>}
                {file.text_url && <a href={file.text_url} target="_blank" rel="noopener noreferrer">추출 텍스트</a>}
                {!file.text_url && file.skipped && <span className="muted">색인에서 뺀 형식</span>}
                {file.is_archive && attachmentId === undefined && <button type="button" className="archive-toggle" aria-expanded={!!openArchives[file.id]} aria-label={`${file.filename} 압축 안 파일 ${openArchives[file.id] ? '접기' : '펼치기'}`} onClick={() => void toggleArchive(file.id)}>{openArchives[file.id] ? '▴' : '▾'} {file.archive_member_count ?? 0}</button>}
              </span>
            </li>
          })}</ul>
          {files.filter(file => file.is_archive && openArchives[file.id]).map(file => {
            const state = archiveMembers[file.id]
            return <div key={file.id} className="archive-panel">
              <div className="archive-panel-head"><strong>{file.filename}</strong><span className="muted">안 파일 {file.archive_member_count ?? 0}개</span></div>
              {state === 'loading' && <p className="muted">목록을 불러오고 있습니다.</p>}
              {typeof state === 'string' && state !== 'loading' && <p className="error" role="alert">{state}</p>}
              {Array.isArray(state) && (state.length === 0 ? <p className="muted">{ARCHIVE_STATUS[file.archive_status ?? ''] || '안 파일 없음'}</p> : <ul className="archive-members">
                {state.map(member => {
                  const statusLabel = member.status !== 'ok' ? (ARCHIVE_STATUS[member.status] ?? member.status) : ''
                  const downloadable = !UNDOWNLOADABLE_MEMBER.has(member.status)
                  const leaf = member.path.split('/').pop() || member.path
                  return <li key={member.ordinal} className="archive-member-row">
                    <span className="archive-member-path">{member.path}</span>
                    <span className="archive-member-size muted">{member.size != null ? size(member.size) : '—'}</span>
                    {statusLabel && <span className="archive-member-status muted">{statusLabel}</span>}
                    <span className="archive-member-actions">
                      {member.has_text && <button type="button" onClick={() => void openMemberText(file.id, member)}>글자</button>}
                      {downloadable && <a href={`/api/mails/${mail.id}/attachments/${file.id}/members/${member.ordinal}`} download={leaf}>받기</a>}
                    </span>
                  </li>
                })}
              </ul>)}
            </div>
          })}
          {memberPreview && <div className="attachment-preview archive-member-text">
            <div className="actions"><h3>{memberPreview.title}</h3><button type="button" onClick={() => setMemberPreview(null)}>닫기</button></div>
            <pre>{memberPreview.text}</pre>
          </div>}
          {selectedPreview && <div className="attachment-preview"><div className="actions"><h3>{selectedPreview.filename}</h3><button type="button" onClick={() => { setPreview(null); setDismissedEvidence(currentEvidence); if (!target) setEvidence(null) }}>닫기</button></div>
            {selectedPreview.text_url && selectedPreview.id === evidenceFile?.id ? <iframe title="첨부 추출 텍스트" src={selectedPreview.text_url} sandbox={SANDBOX} /> : selectedPreview.mime.startsWith('image/') ? <img src={selectedPreview.url} alt={selectedPreview.filename} /> : <iframe title="PDF 미리보기" src={selectedPreview.url} />}
          </div>}
        </section>}
        <iframe ref={iframe} className="mail-body" title="메일 본문" sandbox={SANDBOX} referrerPolicy="no-referrer" src={`${mail.body_url}${external ? '?external=1' : ''}`} onLoad={() => setLoaded(n => n + 1)} />
      </section><aside className="card thread-list"><h3>같은 스레드 · {thread.length}통</h3><ol>{thread.map(item => <li key={item.id} className={item.id === mail.id ? 'current' : ''}><a href={`/mail/${item.id}`} onClick={onSelect ? e => { e.preventDefault(); onSelect(item.id) } : undefined} aria-current={item.id === mail.id ? 'page' : undefined}>
        <MailListContent sender={item.sender_name || item.sender_address || '알 수 없음'} senderTitle={person(item.sender_name, item.sender_address)}
          subject={item.subject} date={item.sent_at} preview={item.preview} hasAttachments={item.has_attachments}
          details={item.restored || item.outside ? <>{item.restored && <span>원본 없음(인용에서 복원)</span>}{item.outside && <span title="가져오기 시작일 전 메일이라 검색·메일함에서 숨깁니다">기간 밖</span>}</> : undefined} />
      </a></li>)}</ol></aside></div>
    </>}
  </Main></div>
}
