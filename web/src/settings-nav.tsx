import { useRef, useState } from 'react'
import { Bot, CalendarClock, Cpu, Database, Mail, Search, SlidersHorizontal, UserRound, Workflow, Wrench } from 'lucide-react'
import './settings.css'

const sections = [
  { name: '일반', group: '내 메일', icon: Mail, title: '메일 표시와 가져오기', hint: '메일함 표시 옵션은 바꾸면 바로 저장됩니다.', terms: '개발자 모드 디버그 질문 화면 실행 진단 외부 이미지 차단 배지 시작일 날짜 기간 Office 워드 엑셀 보안 문서 첨부' },
  { name: '프로필', group: '내 메일', icon: UserRound, title: '내 이름과 업무', hint: '자동 감지한 정보에 빠진 이름이나 주소만 추가하세요.', terms: '사용자 별칭 이메일 계정 주요 업무' },
  { name: '일정', group: '내 메일', icon: CalendarClock, title: '자동 실행 일정', hint: 'AI가 메일을 정리할 시간대와 PC에서 작업을 실행할 일정을 정합니다.', terms: '야간 주말 아침 예약 동기화 스케줄 정기 실행 등록 해제' },
  { name: 'LLM 단계', group: 'AI 설정', icon: Workflow, title: 'AI 연결과 모델', hint: '연결을 등록하고 시험한 뒤 작업별로 사용할 모델을 선택하세요.', terms: 'API 키 서버 주소 인증 Ollama 토큰 공급자 엔드포인트' },
  { name: '에이전트', group: 'AI 설정', icon: Bot, title: '질문과 답변', hint: '답변에 쓸 모델과 실행 한도를 정하고 결과를 평가합니다.', terms: '문맥 압축 상세 기록 시간 제한 동시 실행 서브 에이전트' },
  { name: '도구', group: 'AI 설정', icon: Wrench, title: '도구와 스킬', hint: '변경 사항은 바로 저장되고 다음 질문부터 적용됩니다.', terms: '에이전트 권한 켜기 끄기 사용' },
  { name: '성능', group: '관리', icon: Cpu, title: '처리 속도와 메모리', hint: '여러 요청을 동시에 보내거나 GPU 메모리가 부족할 때 조정하세요.', terms: '외부 API 병렬 동시 처리 수 로컬 모델 VRAM 그래픽' },
  { name: '검색 품질', group: '관리', icon: SlidersHorizontal, title: '검색 결과 개선', hint: '평가 문항으로 검색 결과를 비교하고 검색 방식을 조정합니다.', terms: '질문 후보 평가 리랭커 순위 reranker 점수' },
  { name: '데이터 관리', group: '관리', icon: Database, title: '색인과 데이터 관리', hint: '다시 만들 작업을 선택하기 전에 어떤 데이터가 유지되는지 확인하세요.', terms: '설정 파일 폴더 경로 임베딩 모델 다운로드 검색 색인 재구축 초기화 백업 삭제 복구' },
] as const
export type SettingsTab = typeof sections[number]['name']
const normalize = (value: string) => value.toLowerCase().replace(/\s/g, '')

export function SettingsNav({ tab, onSelect }: { tab: SettingsTab; onSelect: (tab: SettingsTab) => void }) {
  const [query, setQuery] = useState('')
  const list = useRef<HTMLDivElement>(null)
  const words = query.trim().toLowerCase().split(/\s+/)
  const matches = sections.filter(item => {
    const keywords = normalize([item.name, item.title, item.hint, item.terms].join(' '))
    return words.every(word => keywords.includes(word))
  })
  function choose(name: SettingsTab) {
    setQuery('')
    onSelect(name)
    const panel = document.getElementById('settings-content')
    if (panel && panel.getBoundingClientRect().top < 0) panel.scrollIntoView({ block: 'start' })
    requestAnimationFrame(() => list.current?.querySelector<HTMLButtonElement>('[aria-selected=true]')?.focus({ preventScroll: true }))
  }
  return <aside className="settings-nav">
    <label className="settings-search"><Search size={16} />
      <input type="search" aria-label="설정 검색" placeholder="설정 검색" value={query}
        onChange={event => setQuery(event.target.value)}
        onKeyDown={event => {
          if (event.nativeEvent.isComposing) return
          if (event.key === 'Enter' && matches.length) choose(matches[0].name)
          if (event.key === 'Escape') setQuery('')
        }} />
    </label>
    <div ref={list} role="tablist" aria-label="설정 하위 탭" aria-orientation="vertical"
      onKeyDown={event => {
        const buttons = Array.from(event.currentTarget.querySelectorAll('button'))
        const index = buttons.indexOf(event.target as HTMLButtonElement)
        const next = { ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: buttons.length - 1 }[event.key]
        if (next === undefined) return
        event.preventDefault()
        buttons[(next + buttons.length) % buttons.length]?.focus()
      }}>
      {matches.map(({ name, group, icon: Icon }, i) => <button type="button" key={name}
        data-group={group !== matches[i - 1]?.group ? group : undefined}
        role="tab" aria-label={name} aria-selected={name === tab} aria-controls="settings-content"
        onClick={() => choose(name)}><Icon size={17} />{name}</button>)}
    </div>
    {!matches.length && <p role="status">일치하는 설정이 없습니다. 다른 단어로 찾아보세요.</p>}
  </aside>
}

export function SettingsIntro({ tab }: { tab: SettingsTab }) {
  const { title, hint } = sections.find(item => item.name === tab)!
  return <header className="settings-intro"><h3>{title}</h3><p>{hint}</p></header>
}
