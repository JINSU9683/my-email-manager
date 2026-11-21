// Source: https://github.com/ibelick/prompt-kit/blob/5a9496635cc0e1bf7679fe2a9e35d9b36b99c08a/components/prompt-kit/source.tsx
// Commit: 5a9496635cc0e1bf7679fe2a9e35d9b36b99c08a (MIT).
// Local: mail citations open an internal panel; remove external hrefs and favicon requests.
import { HoverCard, HoverCardContent, HoverCardTrigger } from '@/components/ui/hover-card'
import { usePortalContainer } from '@/components/qa-root'
import { cn } from '@/lib/utils'
export function Source({ number, title, sender, description, selected, onClick, children }: {
  number: number; title: string; sender: string; description: string; selected?: boolean; onClick: () => void; children: React.ReactNode
}) {
  const portalContainer = usePortalContainer()
  return <HoverCard openDelay={150} closeDelay={0}><HoverCardTrigger asChild>
    <button type="button" aria-label={`출처 ${number} 열기`} aria-pressed={selected} onClick={onClick}
      className={cn('qa-cite bg-muted text-muted-foreground hover:text-primary inline-flex h-5 items-center rounded-full px-1.5 text-xs tabular-nums', selected && 'bg-primary text-primary-foreground')}>{children}</button>
    </HoverCardTrigger><HoverCardContent portalContainer={portalContainer} className="w-80 space-y-2 p-3">
      <p className="text-sm font-medium">{title}</p><p className="text-xs text-muted-foreground">{sender}</p><p className="line-clamp-3 text-sm">{description}</p>
    </HoverCardContent></HoverCard>
}
