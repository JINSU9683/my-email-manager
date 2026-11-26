/* oxlint-disable react/only-export-components -- The root and its context hooks form one public API. */
import { createContext, useCallback, useContext, useState, useSyncExternalStore, type ReactNode } from 'react'

type Theme = 'dark' | 'light' | 'system'
const ThemeContext = createContext<{ theme: Theme; setTheme: (theme: Theme) => void } | null>(null)
const PortalContext = createContext<HTMLElement | null>(null)
const STORAGE_KEY = 'mailmgr.theme'

function initialTheme(): Theme {
  try {
    const saved = localStorage.getItem(STORAGE_KEY)
    if (saved === 'dark' || saved === 'system') return saved
  } catch { /* A restricted browser still gets the default light theme. */ }
  // 다른 탭이 모두 밝은 화면이라 기본은 라이트다(2026-11-26 e2e: 질문 탭만 어두웠다).
  return 'light'
}

export function QaRoot({ children }: { children: ReactNode }) {
  const [theme, updateTheme] = useState<Theme>(initialTheme)
  const [portalContainer, setPortalContainer] = useState<HTMLDivElement | null>(null)
  const subscribe = useCallback((onChange: () => void) => {
    if (theme !== 'system') return () => {}
    const media = window.matchMedia('(prefers-color-scheme: dark)')
    media.addEventListener('change', onChange)
    return () => media.removeEventListener('change', onChange)
  }, [theme])
  const systemDark = useSyncExternalStore(subscribe, () =>
    theme === 'system' ? window.matchMedia('(prefers-color-scheme: dark)').matches : true,
  () => true)
  const setTheme = (value: Theme) => {
    updateTheme(value)
    try { localStorage.setItem(STORAGE_KEY, value) } catch { /* Keep the in-memory selection. */ }
  }
  const dark = theme === 'dark' || (theme === 'system' && systemDark)
  return <ThemeContext.Provider value={{ theme, setTheme }}>
    <PortalContext.Provider value={portalContainer}>
      <div className={dark ? 'qa-root dark' : 'qa-root'} style={{ colorScheme: dark ? 'dark' : 'light' }}>
        {children}
        {/* Keep this host outside every scrolling/clipping panel. */}
        <div data-qa-portal="" ref={setPortalContainer} />
      </div>
    </PortalContext.Provider>
  </ThemeContext.Provider>
}

export function usePortalContainer() { return useContext(PortalContext) }

export function useQaTheme() {
  const context = useContext(ThemeContext)
  if (!context) throw new Error('useQaTheme requires QaRoot')
  return context
}
