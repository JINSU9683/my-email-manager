import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { Inbox, Layers, Users, Search, Sparkles, ListChecks, Archive, ListFilter, FileWarning, Import, Settings, Mail } from 'lucide-react'
import { DecisionsView, ExcludedView } from './triage.tsx'
import { SettingsView, SetupWizard, SourcesView, type Setup } from './build.tsx'
import { request } from './http.ts'
import { MailViewer } from './viewer.tsx'
import { SearchView } from './search.tsx'
import { RulesView } from './rules.tsx'
import { MailboxView } from './mailbox.tsx'
import { ErrorBoundary } from './error-boundary.tsx'
import { HealthBadge } from './health.tsx'
import { QuoteFailuresView } from './quote-failures.tsx'
import { PeopleView } from './people.tsx'

const AskView = lazy(() => import('./ask.tsx').then(module => ({ default: module.AskView })))
const CardsView = lazy(() => import('./cards.tsx').then(module => ({ default: module.CardsView })))

const TABS = ['메일함', '스레드 카드', '사람', '검색', '질문', '판단함', '제외함', '등재 규칙', '파싱 실패', '초기 구축', '설정'] as const
type Tab = (typeof TABS)[number]
const icons = { 메일함: Inbox, '스레드 카드': Layers, 사람: Users, 검색: Search, 질문: Sparkles, 판단함: ListChecks, 제외함: Archive, '등재 규칙': ListFilter, '파싱 실패': FileWarning, '초기 구축': Import, 설정: Settings }
// 아침 알림은 #decisions로 연다
const HASH: Record<string, Tab> = { '#mail': '메일함', '#cards': '스레드 카드', '#people': '사람', '#sources': '초기 구축', '#decisions': '판단함', '#excluded': '제외함', '#search': '검색', '#settings': '설정', '#rules': '등재 규칙', '#quote-failures': '파싱 실패' }
const HASH_OF: Partial<Record<Tab, string>> = { 메일함: '#mail', '스레드 카드': '#cards', 사람: '#people', '초기 구축': '#sources', 판단함: '#decisions', 제외함: '#excluded', 검색: '#search', 설정: '#settings', '등재 규칙': '#rules', '파싱 실패': '#quote-failures' }
const hashTab = () => {
  if (/^#ask(?:\/\d+)?$/.test(window.location.hash)) return '질문'
  if (/^#people(?:\/.+)?$/.test(window.location.hash)) return '사람'
  return HASH[window.location.hash.replace(/^(#mail|#cards)\/\d+$/, '$1')] ?? null
}

export default function App() {
  const route = /^\/mail\/(\d+)(?:\/attachment\/(\d+))?\/?$/.exec(window.location.pathname)
  return route ? <MailViewer key={window.location.pathname} mailId={Number(route[1])} attachmentId={route[2] ? Number(route[2]) : undefined} /> : <HomeApp />
}

function HomeApp() {
  const [setup, setSetup] = useState<Setup | null>(null)
  const loadSetup = async () => { setSetup(await request<Setup>('/setup')) }
  const [error, setError] = useState(false)
  const [chosenTab, setTab] = useState<Tab | null>(hashTab)
  const askHash = useRef('#ask')
  const cardsLocation = useRef('#cards')
  const otherSearch = useRef('')
  const tab = chosenTab ?? (setup?.completed ? '메일함' : '초기 구축')
  const rememberCards = () => { cardsLocation.current = window.location.search + window.location.hash }
  const choose = (name: Tab) => {
    if (/^#ask(?:\/\d+)?$/.test(window.location.hash)) askHash.current = window.location.hash
    if (tab === '스레드 카드') rememberCards()
    else if (name === '스레드 카드') otherSearch.current = window.location.search
    const search = tab === '스레드 카드' ? otherSearch.current : window.location.search
    const location = name === '스레드 카드'
      ? cardsLocation.current
      : search + (name === '질문' ? askHash.current : HASH_OF[name] ?? '')
    setTab(name)
    window.history.replaceState(null, '', window.location.pathname + location)
    // 마법사는 탭을 나가면 사라지고 돌아올 때 setup으로 단계를 정한다. 처음 받은 값은 그사이
    // 진행(연결 시험·적재 시작·첫 물결)을 모르므로 돌아올 때마다 서버 단계를 다시 받는다.
    if (name === '초기 구축' && setup && !setup.completed) {
      const previous = setup
      setSetup(null)
      request<Setup>('/setup').then(setSetup).catch(() => { setSetup(previous); setError(true) })
    }
  }
  // 구축 전에 마친 뒤에만 쓰는 탭 주소로 들어오면 마법사로 가는 길을 함께 보인다(재점검 새 01).
  const needsSetup = (what: string) => <p className="muted">초기 구축을 마치면 {what}. <button type="button" onClick={() => choose('초기 구축')}>초기 구축으로 가기</button></p>
  const openCardMail = (mid: number) => {
    rememberCards()
    window.history.pushState(null, '', `${window.location.pathname}${otherSearch.current}#mail/${mid}`)
    setTab('메일함')
  }
  const openPersonMailbox = (address: string) => {
    window.history.pushState(null, '', `${window.location.pathname}?participant=${encodeURIComponent(address)}#mail`)
    setTab('메일함')
  }

  useEffect(() => {
    const sync = () => setTab(hashTab())
    window.addEventListener('hashchange', sync)
    window.addEventListener('popstate', sync)
    void request<Setup>('/setup').then(setSetup).catch(() => setError(true))
    return () => {
      window.removeEventListener('hashchange', sync)
      window.removeEventListener('popstate', sync)
    }
  }, [])

  return (
    <div className={`shell workspace${tab === '질문' || tab === '스레드 카드' ? ' compact' : ''}`}>
      <header className="topbar">
        <h1><span className="app-logo"><Mail size={21} /></span><span>이메일 매니저</span></h1>
        <nav aria-label="주요 메뉴">
          {TABS.filter((name) => !['메일함', '스레드 카드', '사람', '검색', '질문', '파싱 실패'].includes(name) || setup?.completed).map((name) => {
            const Icon = icons[name]
            const label = name === '초기 구축' && setup?.completed ? '가져오기' : name
            return (
              <button
                key={name}
                aria-current={name === tab ? 'page' : undefined}
                title={label}
                ref={node => {
                  const menu = node?.parentElement
                  if (node && menu && name === tab && menu.scrollWidth > menu.clientWidth) {
                    menu.scrollLeft = node.offsetLeft - (menu.clientWidth - node.offsetWidth) / 2
                  }
                }}
                type="button"
                className={name === tab ? 'tab active' : 'tab'}
                onClick={() => choose(name)}
              >
                <Icon size={18} /><span>{label}</span>
              </button>
            )
          })}
        </nav>
        <HealthBadge onNavigate={(target) => { choose(target === 'config-errors' ? '설정' : '초기 구축'); window.setTimeout(() => document.getElementById(target ?? 'build-progress')?.scrollIntoView({ behavior: 'smooth' }), 0) }} />
      </header>
      <main className={tab === '메일함' || tab === '스레드 카드' || tab === '사람' ? 'mailbox-main' : tab === '질문' ? 'qa-main' : undefined}>
        <ErrorBoundary key={tab}>
        {error && <p className="error" role="alert">초기 구축 상태를 읽지 못했습니다. 서버 연결을 확인하고 새로고침하세요.</p>}
        <h2>{tab === '초기 구축' && setup?.completed ? '가져오기' : tab}</h2>
        {tab === '질문' ? setup?.completed ? <Suspense fallback={<p>질문 화면을 읽고 있습니다.</p>}><AskView /></Suspense> : needsSetup('질문할 수 있습니다') : tab === '메일함' ? setup?.completed ? <MailboxView /> : needsSetup('메일함을 볼 수 있습니다') : tab === '검색' ? setup?.completed ? <SearchView /> : needsSetup('검색할 수 있습니다') : tab === '판단함' ? (
          <DecisionsView onShowExcluded={() => choose('제외함')} />
        ) : tab === '스레드 카드' ? (
          setup?.completed ? <Suspense fallback={<p>스레드 카드 화면을 읽고 있습니다.</p>}><CardsView onOpenMail={openCardMail} /></Suspense> : needsSetup('스레드 카드를 볼 수 있습니다')
        ) : tab === '사람' ? (
          setup?.completed ? <PeopleView onOpenMailbox={openPersonMailbox} /> : needsSetup('사람을 볼 수 있습니다')
        ) : tab === '제외함' ? (
          <ExcludedView />
        ) : tab === '등재 규칙' ? <RulesView /> : tab === '파싱 실패' ? setup?.completed ? <QuoteFailuresView /> : needsSetup('파싱 실패를 볼 수 있습니다') : tab === '설정' ? <SettingsView /> : setup ? setup.completed ? <SourcesView /> : <SetupWizard setup={setup} onCompleted={loadSetup} /> : <p className="muted">초기 구축 상태를 확인하고 있습니다.</p>}
        </ErrorBoundary>
      </main>
    </div>
  )
}
