import { Monitor, Moon, Sun } from 'lucide-react'
import { usePortalContainer, useQaTheme } from './qa-root'
import { Button } from './ui/button'
import { DropdownMenu, DropdownMenuContent, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from './ui/dropdown-menu'

export function ThemeToggle() {
  const { theme, setTheme } = useQaTheme()
  const portalContainer = usePortalContainer()
  const Icon = theme === 'system' ? Monitor : theme === 'light' ? Sun : Moon
  return <DropdownMenu>
    <DropdownMenuTrigger asChild>
      <Button variant="outline" size="icon" aria-label="테마 선택"><Icon /></Button>
    </DropdownMenuTrigger>
    <DropdownMenuContent portalContainer={portalContainer} align="end">
      <DropdownMenuRadioGroup value={theme} onValueChange={value => {
        if (value === 'dark' || value === 'light' || value === 'system') setTheme(value)
      }}>
        <DropdownMenuRadioItem value="dark"><Moon />다크</DropdownMenuRadioItem>
        <DropdownMenuRadioItem value="light"><Sun />라이트</DropdownMenuRadioItem>
        <DropdownMenuRadioItem value="system"><Monitor />시스템</DropdownMenuRadioItem>
      </DropdownMenuRadioGroup>
    </DropdownMenuContent>
  </DropdownMenu>
}
