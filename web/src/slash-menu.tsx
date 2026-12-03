import { useEffect, useRef } from 'react'
import { cn } from './lib/utils'
import { SLASH_MENU_ID, optionId, invocationLabel, type CommandGroups, type CommandItem } from './slash-commands'

export function SlashMenu({ groups, active, onPick }: {
  groups: CommandGroups
  active: string | undefined
  onPick: (item: CommandItem) => void
}) {
  const selected = useRef<HTMLDivElement>(null)
  useEffect(() => { selected.current?.scrollIntoView({ block: 'nearest' }) }, [active])
  const sections = [
    { label: '명령', items: groups.builtin },
    { label: '스킬', items: groups.skill },
  ]
  return (
    <div className="absolute inset-x-0 bottom-full z-20 mb-2 overflow-hidden rounded-xl border border-border bg-popover text-popover-foreground shadow-lg">
      <div id={SLASH_MENU_ID} role="listbox" aria-label="슬래시 명령" className="max-h-[min(19rem,40vh)] overflow-y-auto p-1">
        {sections.map(({ label, items }) => items.length > 0 && (
          <div key={label} role="group" aria-label={label}>
            <div aria-hidden className="px-2 py-1 text-xs text-muted-foreground">{label}</div>
            {items.map(item => (
              <div key={item.name} id={optionId(item.name)} role="option"
                ref={active === item.name ? selected : undefined} aria-selected={active === item.name}
                aria-disabled={item.disabled}
                className={cn('flex items-center gap-2 rounded-md px-2 py-1.5 text-sm',
                  item.disabled ? 'opacity-50' : 'cursor-pointer hover:bg-accent',
                  active === item.name && 'bg-accent text-accent-foreground')}
                onMouseDown={event => event.preventDefault()}
                onClick={() => { if (!item.disabled) onPick(item) }}>
                <code className="shrink-0 font-medium">/{item.name}</code>
                <span className="min-w-0 flex-1 truncate text-muted-foreground" title={item.description}>{item.description}</span>
                {item.kind === 'skill' && <small className="shrink-0 text-muted-foreground">{invocationLabel(item.invocation)}</small>}
              </div>
            ))}
          </div>
        ))}
        {!groups.builtin.length && !groups.skill.length && <p className="p-2 text-sm text-muted-foreground">맞는 명령 없음</p>}
      </div>
      <p className="border-t border-border px-3 py-1.5 text-xs text-muted-foreground">↑↓ 고르기 · Enter/Tab 넣기 · Esc 닫기</p>
    </div>
  )
}
