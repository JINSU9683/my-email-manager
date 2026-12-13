import { CodeXml } from 'lucide-react'
import { useDeveloperMode, toggleDeveloperMode } from './hooks/use-developer-mode'

export function QaModeSwitch({ compact = false }: { compact?: boolean }) {
  const active = useDeveloperMode()
  if (compact) return <button className="qa-mode" aria-pressed={active} onClick={toggleDeveloperMode}
    title={active ? '일반 화면으로 전환' : '개발자 모드로 전환'} aria-label="개발자 모드">
    <CodeXml size={16} /><span>{active ? '개발자 모드' : '개발자'}</span>
  </button>
  return <section className="card qa-mode-setting">
    <div><h3>질문 화면</h3>
      <label htmlFor="qa-developer">개발자 모드</label>
      <p className="muted" id="qa-mode-help">질문마다 실행 과정, 모델·도구 입출력과 토큰 사용량을 펼쳐 봅니다. 이 브라우저에 바로 적용되며 기록 저장은 설정 → 에이전트 → 상세 기록에서 관리합니다.</p>
    </div>
    <button type="button" id="qa-developer" className="switch" role="switch" aria-checked={active}
      aria-describedby="qa-mode-help" onClick={toggleDeveloperMode} />
  </section>
}
