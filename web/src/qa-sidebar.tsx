import { useState } from 'react'
import { MoreHorizontal, Plus, MessageSquare, PanelLeftClose, PanelLeftOpen, Pencil, Trash2 } from 'lucide-react'
import { usePortalContainer } from './components/qa-root'
import { ThemeToggle } from './components/theme-toggle'
import { Sidebar, SidebarHeader, SidebarContent, SidebarFooter, SidebarGroup, SidebarGroupLabel, SidebarMenu, SidebarMenuItem, SidebarMenuButton, SidebarMenuAction, useSidebar } from './components/ui/sidebar'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from './components/ui/dropdown-menu'
import { Button } from './components/ui/button'
import { Input } from './components/ui/input'

type Title = { id: number; title: string; running: boolean; updated_at: string }
function groupDate(value: string) {
  const today = new Date(); today.setHours(0, 0, 0, 0)
  const date = new Date(value); date.setHours(0, 0, 0, 0)
  const days = Math.round((today.getTime() - date.getTime()) / 86400000)
  return days <= 0 ? '오늘' : days === 1 ? '어제' : days < 7 ? '지난 7일' : days < 30 ? '지난 30일' : '그 이전'
}
export function ConversationSidebar({ titles, current, traceEnabled, navigate, rename, remove }: {
  titles: Title[]; current: number | null; traceEnabled: boolean; navigate: (id: number | null) => void; rename: (id: number, title: string) => Promise<void>; remove: (id: number) => Promise<void>
}) {
  const { state, isMobile, toggleSidebar, setOpenMobile } = useSidebar()
  const portalContainer = usePortalContainer()
  const [query, setQuery] = useState('')
  const filtered = titles.filter(t => t.title.toLowerCase().includes(query.trim().toLowerCase()))
  const [editing, setEditing] = useState<number | null>(null)
  const [name, setName] = useState('')
  const [deleting, setDeleting] = useState<number | null>(null)
  const [saving, setSaving] = useState(false)
  const go = (id: number | null) => { navigate(id); setQuery(''); setOpenMobile(false); setDeleting(null); setEditing(null) }
  const save = async (id: number) => { if (!name.trim() || name.trim().length > 100 || saving) return; setSaving(true); try { await rename(id, name.trim()); setEditing(null) } catch { /* The caller displays the API error; keep the edit available. */ } finally { setSaving(false) } }
  const collapsed = state === 'collapsed' && !isMobile
  return <Sidebar collapsible="icon" className="qa-sidebar"><SidebarHeader>
    <Button variant="ghost" size="icon" aria-label={collapsed ? '대화 목록 펼치기' : '대화 목록 접기'} onClick={toggleSidebar}>{collapsed ? <PanelLeftOpen /> : <PanelLeftClose />}</Button>
    <Button variant="ghost" onClick={() => go(null)} aria-label="새 대화"><Plus />{!collapsed && '새 대화'}</Button>
    {!collapsed && <Input type="search" aria-label="대화 제목 검색" placeholder="대화 제목 검색" value={query} onChange={e => setQuery(e.target.value)} />}
  </SidebarHeader><SidebarContent aria-label="대화 목록">
    {!collapsed && !!titles.length && !filtered.length && <p className="p-3 text-sm text-muted-foreground">일치하는 대화가 없습니다.</p>}
    {!titles.length && !collapsed && <p className="p-3 text-sm text-muted-foreground">이전 대화가 없습니다.</p>}
    {['오늘', '어제', '지난 7일', '지난 30일', '그 이전'].map(group => {
      const items = (collapsed ? titles : filtered).filter(t => groupDate(t.updated_at) === group)
      return !!items.length && <SidebarGroup key={group}><SidebarGroupLabel>{group}</SidebarGroupLabel><SidebarMenu>{items.map(t => <SidebarMenuItem key={t.id}>
        {editing === t.id ? <Input autoFocus aria-label="대화 이름" value={name} maxLength={100} disabled={saving} onChange={e => setName(e.target.value)} onKeyDown={e => { if (e.nativeEvent.isComposing || e.keyCode === 229) return; if (e.key === 'Enter') { e.preventDefault(); void save(t.id) } if (e.key === 'Escape') { e.preventDefault(); setEditing(null) } }} /> : <>
          <SidebarMenuButton isActive={current === t.id} onClick={() => go(t.id)} title={t.title}><MessageSquare /><span>{t.title}{t.running && ' · 실행 중'}</span></SidebarMenuButton>
          <DropdownMenu><DropdownMenuTrigger asChild><SidebarMenuAction aria-label={`${t.title} 메뉴`}><MoreHorizontal /></SidebarMenuAction></DropdownMenuTrigger><DropdownMenuContent portalContainer={portalContainer} side="right" align="start">
            <DropdownMenuItem onSelect={() => { setName(t.title); setEditing(t.id) }}><Pencil />이름 바꾸기</DropdownMenuItem>
            <DropdownMenuItem onSelect={() => setDeleting(t.id)}><Trash2 />삭제</DropdownMenuItem>
          </DropdownMenuContent></DropdownMenu>
        </>}
        {deleting === t.id && <div className="p-2 text-sm"><p>이 대화를 삭제할까요?</p><Button variant="destructive" size="sm" onClick={() => void remove(t.id).then(() => setDeleting(null))}>삭제 확인</Button><Button variant="ghost" size="sm" onClick={() => setDeleting(null)}>취소</Button></div>}
      </SidebarMenuItem>)}</SidebarMenu></SidebarGroup>
    })}
  </SidebarContent><SidebarFooter><ThemeToggle />{traceEnabled && !collapsed && <span className="text-xs text-muted-foreground">상세 기록 켜짐</span>}</SidebarFooter></Sidebar>
}
