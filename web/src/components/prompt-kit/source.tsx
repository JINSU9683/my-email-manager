// Source: https://github.com/ibelick/prompt-kit/blob/5a9496635cc0e1bf7679fe2a9e35d9b36b99c08a/components/prompt-kit/source.tsx
// Commit: 5a9496635cc0e1bf7679fe2a9e35d9b36b99c08a (MIT).
// Local: mail citations open an internal panel; remove external hrefs and favicon requests.
import { HoverCard, HoverCardContent, HoverCardTrigger } from '@/components/ui/hover-card'
import { usePortalContainer } from '@/components/qa-root'
import { FileText, ArrowUpRight } from 'lucide-react'
import { cn } from '@/lib/utils'
export function Source({ number, title, sender, date, kind, gone, description, selected, onClick, children }: {
  number: number; date?: string; kind?: string; gone?: boolean; title: string; sender: string; description: string; selected?: boolean; onClick: () => void; children: React.ReactNode
}) {
  const portalContainer = usePortalContainer()
  return <HoverCard openDelay={150} closeDelay={180}><HoverCardTrigger asChild>
    <button type="button" aria-label={`출처 ${number} 열기`} aria-pressed={selected} onClick={onClick}
      className={cn('qa-cite bg-muted text-muted-foreground hover:text-primary inline-flex h-5 items-center rounded-full px-1.5 text-xs tabular-nums', selected && 'bg-primary text-primary-foreground')}>{children}</button>
    </HoverCardTrigger><HoverCardContent portalContainer={portalContainer} collisionPadding={12} className="qa-cite-preview w-96 space-y-2 rounded-xl p-4">
      <header><FileText size={15} />{kind} · 출처 {number}{date && <time>{date}</time>}</header>
      <p className="line-clamp-2 font-semibold">{title}</p>
      {sender && <p className="line-clamp-1 text-sm text-muted-foreground">{sender}</p>}
      {description && <blockquote className="line-clamp-4">{description}</blockquote>}
      {gone ? <p className="text-sm text-muted-foreground">원문을 열 수 없습니다.</p> :
        <button type="button" onClick={onClick}>출처 확인하기 <ArrowUpRight size={14} /></button>}
    </HoverCardContent></HoverCard>
}
