import { LayoutGrid, LayoutTemplate, List, ListChecks, Network, PanelLeftClose, PanelLeftOpen } from 'lucide-react'
import type { ComponentProps } from 'react'
import { ThemeToggle } from './components/theme-toggle'
import { Button } from './components/ui/button'
import {
  Sidebar, SidebarContent, SidebarFooter, SidebarGroup, SidebarGroupLabel,
  SidebarHeader, SidebarMenu, SidebarMenuButton, SidebarMenuItem, useSidebar,
} from './components/ui/sidebar'

const VIEWS = [
  { value: 'board', label: '보드', icon: LayoutGrid },
  { value: 'list', label: '목록', icon: List },
  { value: 'graph', label: '그래프', icon: Network },
  { value: 'priority', label: '중요도', icon: LayoutTemplate },
  { value: 'feed', label: '피드', icon: ListChecks },
] as const

export type CardsMode = typeof VIEWS[number]['value']

export function CardsSidebar({ view, onSelect, onMobileCloseAutoFocus }: {
  view: CardsMode
  onSelect: (view: CardsMode) => void
  onMobileCloseAutoFocus: ComponentProps<typeof Sidebar>['onMobileCloseAutoFocus']
}) {
  const { isMobile, state, toggleSidebar, setOpenMobile } = useSidebar()
  const collapsed = state === 'collapsed' && !isMobile
  const toggleLabel = isMobile ? '보기 메뉴 닫기' : collapsed ? '보기 메뉴 펼치기' : '보기 메뉴 접기'
  return <Sidebar collapsible="icon" dialogTitle="스레드 카드 보기" dialogDescription="보기와 테마 선택"
    onMobileCloseAutoFocus={onMobileCloseAutoFocus}>
    <SidebarHeader>
      <Button variant="ghost" size="icon" aria-label={toggleLabel} onClick={toggleSidebar}>
        {collapsed ? <PanelLeftOpen /> : <PanelLeftClose />}
      </Button>
    </SidebarHeader>
    <SidebarContent>
      <nav aria-label="스레드 카드 보기">
        <SidebarGroup>
          <SidebarGroupLabel>보기</SidebarGroupLabel>
          <SidebarMenu>
            {VIEWS.map(({ value, label, icon: Icon }) => <SidebarMenuItem key={value}>
              <SidebarMenuButton aria-label={label} aria-pressed={view === value} isActive={view === value} tooltip={label}
                onClick={() => { onSelect(value); setOpenMobile(false) }}>
                <Icon aria-hidden="true" /><span>{label}</span>
              </SidebarMenuButton>
            </SidebarMenuItem>)}
          </SidebarMenu>
        </SidebarGroup>
      </nav>
    </SidebarContent>
    <SidebarFooter><ThemeToggle /></SidebarFooter>
  </Sidebar>
}
