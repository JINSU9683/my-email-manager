import { useEffect, useState } from 'react'
import { HttpError, noteConfigVersion, request } from './http.ts'
import { HEALTH_REFRESH_EVENT } from './lib/health-refresh.ts'

type Health = {
  config_errors?: { file: string; line: number; message: string }[]
  config_version?: string
  recent_error?: { time: string; summary: string } | null
  search_warmup?: { ready: boolean }
  build?: { id: number; state: string; kind: string | null; pause_reason?: string | null; cancelling?: boolean
    resume_in_seconds?: number; resume_at?: string | null; progress_done: number; progress_total: number | null } | null
}

const STAGE: Record<string, string> = {
  'ingestion.normalize': '정규화', 'triage.classify': '등재 판정', 'attachments.extract': '첨부 추출',
  'attachments.office': 'Office 추출', 'interpretation.recent': '최근 메일부터 AI 정리',
  'attachments.lineage': '문서 계보',
  'interpretation.files': '이미지·첨부 설명', 'interpretation.mails': '메일 요약',
  'interpretation.thread_cards': '스레드 카드',
  'interpretation.signatures': '서명 정리', 'interpretation.person_cards': '인물 카드', 'ingestion.okf_render': '메일 Markdown', 'search.index': '검색 색인',
  'ingestion.pst_capture': 'PST 가져오기', 'app.pending_pst': '대기 PST 읽기', 'app.outlook_sync': 'Outlook 동기화',
  'ingestion.com_capture': 'Outlook 전체 읽기', 'ingestion.first_batch': '첫 배치 가져오기',
}

export function HealthBadge({ onNavigate }: { onNavigate: (target?: string) => void }) {
  const [health, setHealth] = useState<Health | null>(null)
  const [offline, setOffline] = useState(false)
  const [resumeError, setResumeError] = useState('')
  const [resuming, setResuming] = useState(false)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    let disposed = false
    let pending: AbortController | null = null
    const poll = async () => {
      pending?.abort()
      const controller = new AbortController()
      pending = controller
      const timeout = window.setTimeout(() => controller.abort(), 4500)
      try {
        const data = await request<Health>('/health', undefined, controller.signal)
        noteConfigVersion(data.config_version)
        if (!disposed && pending === controller) { setHealth(data); setOffline(false) }
      } catch (e) {
        if (!disposed && pending === controller) {
          if (e instanceof HttpError) {
            setHealth({ recent_error: { time: new Date().toISOString(), summary: '헬스 확인 중 서버 오류 발생' } })
            setOffline(false)
          } else setOffline(true)
        }
      } finally { window.clearTimeout(timeout) }
    }
    let timer: number | null = null
    const stopTimer = () => {
      if (timer !== null) {
        window.clearInterval(timer)
        timer = null
      }
    }
    const startTimer = () => {
      stopTimer()
      timer = window.setInterval(() => {
        if (!document.hidden) void poll()
      }, 5000)
    }
    const onVisibilityChange = () => {
      if (document.hidden) {
        stopTimer()
        const prev = pending
        pending = null
        prev?.abort()
      } else {
        void poll()
        startTimer()
      }
    }
    if (!document.hidden) {
      void poll()
      startTimer()
    }
    const now = () => { if (!document.hidden) void poll() }
    window.addEventListener(HEALTH_REFRESH_EVENT, now)
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => {
      disposed = true
      stopTimer()
      window.removeEventListener(HEALTH_REFRESH_EVENT, now)
      document.removeEventListener('visibilitychange', onVisibilityChange)
      const prev = pending
      pending = null
      prev?.abort()
    }
  }, [revision])
  const build = health?.build
  const autoPaused = build?.state === 'paused' && build.pause_reason === 'user_active'
  const warming = health?.search_warmup?.ready === false
  const label = offline ? '서버 연결 끊김' : health?.recent_error ? '서버 오류 발생' : health?.config_errors?.length ? '설정 파일 오류' : warming ? '검색 준비 중'
    : build?.cancelling ? '이번 가져오기 취소 중'
    : autoPaused ? `사용 중 · 가져오기 일시중지(${Math.max(1, Math.ceil((build.resume_in_seconds ?? 0) / 60))}분 뒤 재개)`
    : build?.state === 'paused' ? `가져오기 일시중지 · ${build.pause_reason === 'user' ? '사용자 요청' : '재개 대기'}`
    : build && ['running', 'queued'].includes(build.state) ? `가져오기 실행 중 · ${STAGE[build.kind ?? ''] ?? '준비 중'} · ${build.progress_done ?? 0}/${build.progress_total ?? '?'}`
    : health ? '정상 대기' : '연결 확인 중'
  const resume = async () => {
    setResuming(true); setResumeError('')
    try { await request('/builds/resume-now', {}); setRevision(value => value + 1) }
    catch (e) { setResumeError(e instanceof Error ? e.message : '재개하지 못했습니다.') }
    finally { setResuming(false) }
  }
  return <div className="health-status" aria-live="polite">
    <button className={`status health-badge${offline || health?.recent_error || health?.config_errors?.length ? ' bad' : ''}`} onClick={() => onNavigate(health?.config_errors?.length ? 'config-errors' : 'build-progress')}
      title={health?.recent_error ? `${new Date(health.recent_error.time).toLocaleString('ko-KR')} · ${health.recent_error.summary}` : health?.config_errors?.length ? '설정 파일 오류 목록으로 이동' : '가져오기 탭의 진행 표로 이동'}>{label}</button>
    {!offline && !health?.recent_error && !warming && autoPaused && !build?.cancelling && <button disabled={resuming} onClick={() => void resume()}>지금 재개</button>}
    {resumeError && <span role="alert" className="error">{resumeError}</span>}
  </div>
}
