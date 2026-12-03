import { X } from 'lucide-react'
import type { CommandItem } from './slash-commands'

export function CommandChip({ item, onRemove }: { item: CommandItem; onRemove?: () => void }) {
  const label = '명령 /' + item.name
  return (
    <span role="group" aria-label={label} className="inline-flex w-fit shrink-0 items-center gap-1 rounded-md bg-primary/10 px-2 py-1 align-middle text-sm font-medium text-primary">
      /{item.name}
      {onRemove && <button type="button" aria-label={label + ' 지우기'}
        className="cursor-pointer rounded-sm p-0.5 hover:bg-primary/15 focus-visible:outline focus-visible:outline-primary"
        onClick={onRemove}><X className="size-3" aria-hidden /></button>}
    </span>
  )
}
