import { Source } from './components/prompt-kit/source'
import { memo } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

const ELEMENTS = ['p', 'strong', 'em', 'del', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'pre', 'code', 'blockquote', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'br', 'a', 'img']
// 서버가 조립한 출처 링크: 메일 출처는 #cite-번호-순번(근거 문장), 조회 조건 출처는 #cite-번호
const CITE = /^#cite-(\d+)(?:-(\d+))?$/
const mailImage = (url: string) => /^\/api\/mails\/(\d+)\/images\/[a-f0-9]{64}$/.exec(url)
// 서버가 답의 mail:번호 표기를 바꾼 메일 뷰어 링크(장부에 있는 메일만).
const MAIL_LINK = /^\/mail\/\d+$/

// 검증 전에는 읽기용 서식만 허용한다. 출처와 원문 열기는 확정 답변에서만 가능하다.
const PREVIEW_ELEMENTS = ELEMENTS.filter(tag => tag !== 'a' && tag !== 'img')
export const DraftPreview = memo(function DraftPreview({ text }: { text: string }) {
  return <section className="qa-preview" aria-label="확인 전 답변">
    <span>초안 · 근거 확인 전</span>
    <div className="qa-answer"><Markdown remarkPlugins={[remarkGfm]} allowedElements={PREVIEW_ELEMENTS}
      unwrapDisallowed skipHtml components={{
        table: ({ children }) => <div className="qa-table"><table>{children}</table></div>,
      }}>{text}</Markdown></div>
  </section>
})

type Props = {
  text: string
  citationPreview?: (number: number, seq?: number) => { title: string; sender: string; description: string }
  selected?: number
  imageMailIds: number[]
  onCitation: (number: number, seq?: number) => void
  onImage: (url: string, alt: string, mailId: number) => void
}

export function AnswerMarkdown({ text, selected, citationPreview, imageMailIds, onCitation, onImage }: Props) {
  const allowedImage = (url: string) => { const match = mailImage(url); return !!match && imageMailIds.includes(Number(match[1])) }
  return <div className="qa-answer"><Markdown remarkPlugins={[remarkGfm]} allowedElements={ELEMENTS} unwrapDisallowed skipHtml
    urlTransform={url => CITE.test(url) || MAIL_LINK.test(url) || allowedImage(url) ? url : ''}
    components={{
      a: ({ href, children }) => {
        if (MAIL_LINK.test(href ?? '')) return <a className="qa-mail-link" href={href} target="_blank" rel="noreferrer">{children}</a>
        const match = CITE.exec(href ?? '')
        if (!match) return <>{children}</>
        const number = Number(match[1]), seq = match[2] === undefined ? undefined : Number(match[2])
        const preview = citationPreview?.(number, seq) ?? { title: `출처 ${number}`, sender: '', description: '' }
        return <Source number={number} {...preview} selected={selected === number} onClick={() => onCitation(number, seq)}>{children}</Source>
      },
      img: ({ src, alt }) => {
        const match = typeof src === 'string' && allowedImage(src) ? mailImage(src) : null
        return match && typeof src === 'string' ? <button type="button" className="qa-image" aria-label={`${alt || '내용 이미지'} 확대`} onClick={() => onImage(src, alt || '내용 이미지', Number(match[1]))}><img src={src} alt={alt ?? ''} loading="lazy" /></button> : null
      },
      table: ({ children }) => <div className="qa-table"><table>{children}</table></div>,
    }}
  >{text}</Markdown></div>
}
