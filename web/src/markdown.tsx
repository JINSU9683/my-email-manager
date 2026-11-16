import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

const ELEMENTS = ['p', 'strong', 'em', 'del', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'pre', 'code', 'blockquote', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'br', 'a', 'img']
// 서버가 조립한 출처 링크: 메일 출처는 #cite-번호-순번(근거 문장), 조회 조건 출처는 #cite-번호
const CITE = /^#cite-(\d+)(?:-(\d+))?$/
const mailImage = (url: string) => /^\/api\/mails\/(\d+)\/images\/[a-f0-9]{64}$/.exec(url)

type Props = {
  text: string
  selected?: number
  imageMailIds: number[]
  onCitation: (number: number, seq?: number) => void
  onImage: (url: string, alt: string, mailId: number) => void
}

export function AnswerMarkdown({ text, selected, imageMailIds, onCitation, onImage }: Props) {
  const allowedImage = (url: string) => { const match = mailImage(url); return !!match && imageMailIds.includes(Number(match[1])) }
  return <div className="qa-answer"><Markdown remarkPlugins={[remarkGfm]} allowedElements={ELEMENTS} unwrapDisallowed skipHtml
    urlTransform={url => CITE.test(url) || allowedImage(url) ? url : ''}
    components={{
      a: ({ href, children }) => {
        const match = CITE.exec(href ?? '')
        return match ? <button type="button" className={`qa-cite${selected === Number(match[1]) ? ' selected' : ''}`} aria-label={`출처 ${match[1]} 열기`} aria-pressed={selected === Number(match[1])} onClick={() => onCitation(Number(match[1]), match[2] === undefined ? undefined : Number(match[2]))}>{children}</button> : <>{children}</>
      },
      img: ({ src, alt }) => {
        const match = typeof src === 'string' && allowedImage(src) ? mailImage(src) : null
        return match && typeof src === 'string' ? <button type="button" className="qa-image" aria-label={`${alt || '내용 이미지'} 확대`} onClick={() => onImage(src, alt || '내용 이미지', Number(match[1]))}><img src={src} alt={alt ?? ''} loading="lazy" /></button> : null
      },
      table: ({ children }) => <div className="qa-table"><table>{children}</table></div>,
    }}
  >{text}</Markdown></div>
}
