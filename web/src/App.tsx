import { useEffect, useState } from 'react'
import { DecisionsView, ExcludedView } from './triage.tsx'

type Health = { status: string; version: string }

// 화면 골격: 상단 탭과 서버 연결 상태만 보여 준다. 기능 화면은 각 단계에서 채운다.
const TABS = ['초기 구축', '판단함', '제외함', '설정'] as const
type Tab = (typeof TABS)[number]
// 아침 알림은 #decisions로 연다
const HASH: Record<string, Tab> = { '#decisions': '판단함', '#excluded': '제외함' }
const HASH_OF: Partial<Record<Tab, string>> = { 판단함: '#decisions', 제외함: '#excluded' }

export default function App() {
  const [health, setHealth] = useState<Health | null>(null)
  const [error, setError] = useState(false)
  const [tab, setTab] = useState<Tab>(HASH[window.location.hash] ?? '초기 구축')
  const choose = (name: Tab) => {
    setTab(name)
    window.history.replaceState(null, '', HASH_OF[name] ?? window.location.pathname)
  }

  useEffect(() => {
    fetch('/api/health')
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error(String(res.status)))))
      .then((data: Health) => setHealth(data))
      .catch(() => setError(true))
  }, [])

  return (
    <div className="shell">
      <header className="topbar">
        <h1>이메일 매니저</h1>
        <nav>
          {TABS.map((name) => (
            <button
              key={name}
              type="button"
              className={name === tab ? 'tab active' : 'tab'}
              onClick={() => choose(name)}
            >
              {name}
            </button>
          ))}
        </nav>
        <span className={error ? 'status bad' : 'status'}>
          {error ? '서버 연결 실패' : health ? `서버 연결됨 · v${health.version}` : '연결 확인 중'}
        </span>
      </header>
      <main>
        <h2>{tab}</h2>
        {tab === '판단함' ? (
          <DecisionsView onShowExcluded={() => choose('제외함')} />
        ) : tab === '제외함' ? (
          <ExcludedView />
        ) : (
          <p className="muted">이 화면은 아직 준비 중입니다.</p>
        )}
      </main>
    </div>
  )
}
