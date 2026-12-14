import { useCallback, useEffect, useRef, useState } from 'react'
import { cachedRequest, request } from './http.ts'
import { usePoll } from './hooks/use-poll.ts'
import { refreshHealth } from './lib/health-refresh.ts'
import { SettingsIntro, SettingsNav, type SettingsTab } from './settings-nav.tsx'
import { SearchQuality } from './search-quality.tsx'
import { MailboxSettings } from './mailbox.tsx'
import { Connections, LlmSettings } from './llm-settings.tsx'
import { QaStageModels, StageGroupModels } from './qa-stage-models.tsx'
import { AgentSettings } from './agent-settings.tsx'
import { ToolSettings } from './tool-settings.tsx'
import { ProfileCard } from './profile.tsx'
import { QaModeSwitch } from './qa-mode'
import { StartDateNote, StartDatePanel } from './start-date.tsx'
import { duration } from './lib/duration.ts'
import { ResetPanel } from './reset.tsx'
import { FoldedHints, HintBlock, Titled } from './info.tsx'
import { useHint } from './hint.tsx'
import { REQUIRED_OLLAMA_MODELS } from './lib/ollama.ts'

export type Setup = {
  completed: boolean; current_step: number; embedding_model: string | null
  model_locked: boolean; data_dir: string; ollama_tested: boolean
}
type Candidate = { name: string; model: string; size: string; vram_gb: number; score: string; license: string; available: boolean; speed: string }
type Download = { state: string; model: string | null; received_bytes: number; total_bytes: number; error?: string }
type Source = { id: number; kind: string; display_name: string; path: string | null; status: string; mail_count: number; last_scan_at: string | null; folder_count: number; fallback: boolean }
type Folder = { entry_id: string; store_id: string; path: string; name: string; count: number; depth: number; default: boolean; selectable: boolean; pst?: boolean }

type Step = { id: number; kind: string; wave?: number; source_name: string | null; state: string | null; progress_done: number | null; progress_total: number | null; failures: number; result: { path?: string; deferred?: boolean; remaining_mails?: number; processed_mails?: number; elapsed_seconds?: number } }
type Build = { id: number; kind: string; state: string; error: string | null; pause_reason?: string | null; gpu_waiting?: { required_gb: number; available_gb: number; started_at: string } | null; pausing?: boolean; cancelling?: boolean; usable?: boolean; searchable_mails?: number; remaining_mails?: number; office_pending?: number; stage_totals?: Record<string, number>; waves?: { current: number; total: number; remaining: number; size: number; period: { from: string; to: string } | null } | null; steps: Step[]
  phase?: 'first_batch' | 'capture' | 'wave' | 'rest' | null; ready_eta_seconds?: number | null
  now?: { kind: string; done: number; total: number | null; source_name: string | null; eta_seconds: number | null } | null }
type Failure = { id: number; step_id: number; label: string; error: string; attempts: number }
type StageProgress = { kind: string; state: string; processed: number; cumulative: number; last_at: string | null; error: string | null; rate_wait_seconds?: number | null; deferred?: boolean }
const STATE: Record<string, string> = { queued: '대기', running: '진행 중', paused: '일시정지', done: '완료', cancelled: '취소됨', failed: '실패', active: '등록됨', unregistered: '등록 해제됨', pending_locked: 'Outlook이 사용 중이라 대기', added: '새로 추가됨', exists: '이미 등록됨', error: '추가 실패' }
const STAGE: Record<string, string> = { 'ingestion.pst_capture': 'PST 가져오기', 'ingestion.com_capture': 'Outlook 전체 읽기', 'ingestion.normalize': '정규화', 'triage.classify': '등재 판정', 'attachments.extract': '첨부 텍스트 추출', 'interpretation.files': '이미지·첨부 설명', 'interpretation.mails': '메일 요약', 'interpretation.signatures': '서명 정리', 'interpretation.person_cards': '인물 카드', 'ingestion.okf_render': '메일 Markdown', 'search.index': '검색 색인' }
const RUN_RESULT: Record<string, string> = { com: 'COM 동기화', pst_fallback: '대체 PST', skipped: '건너뜀', failed: '동기화 실패', pst: '대기 PST 읽기', locked: 'Outlook이 사용 중 · 야간에 다시 시도' }
const BUILD_KIND: Record<string, string> = { initial: '처음 가져오기', pst_add: 'PST 추가', retry: '실패 항목 재시도', rebuild_index: '검색 색인 다시 만들기', hourly: '1시간 수집', nightly: '야간 동기화', sync: '지금 동기화' }
BUILD_KIND.rules = '등재 규칙 적용'
BUILD_KIND.quote_reparse = '인용 다시 파싱'
BUILD_KIND.thread_merge_refresh = '스레드 병합 결과 갱신'
STAGE['app.pending_pst'] = '대기 PST 읽기'
STAGE['app.outlook_sync'] = 'Outlook 동기화'
STAGE['interpretation.recent'] = '최근 메일부터 AI 정리'
STAGE['interpretation.thread_cards'] = '스레드 카드'
STAGE['attachments.office'] = 'Office 보안 문서 텍스트 추출'
STAGE['attachments.lineage'] = '문서 계보'
STAGE['ingestion.first_batch'] = '첫 배치 가져오기'

// 배치 상태 줄 뒤에 붙는 지금 단계·남은 시간(초기 구축 설계 "지금 단계와 남은 시간").
function nowText(build: Build) {
  const parts: string[] = []
  const now = build.now
  if (now) {
    const source = now.source_name ? `(${now.source_name})` : ''
    const total = now.total != null ? ` / ${now.total.toLocaleString('ko-KR')}` : ''
    // 첫 배치 단계의 수는 메일이 아니라 PST 안 항목을 훑은 수다(재점검 새 03).
    parts.push(now.kind === 'ingestion.first_batch'
      ? `지금 메일 날짜 훑기·첫 배치 가져오기${source}(PST 항목 ${now.done.toLocaleString('ko-KR')}${total})`
      : `지금 ${STAGE[now.kind] ?? now.kind}${source} ${now.done.toLocaleString('ko-KR')}${total}`)
    if (now.eta_seconds != null) parts.push(`이 단계 ${duration(now.eta_seconds)}`)
  }
  if (build.ready_eta_seconds != null) parts.push(`검색 시작까지 ${duration(build.ready_eta_seconds)}`)
  return parts.length ? ` · ${parts.join(' · ')}` : ''
}

function waveLine(build: Build) {
  const waves = build.waves
  if (!waves) return null
  if (['done', 'cancelled'].includes(build.state)) return waves.total > 1 ? `배치 ${waves.total.toLocaleString('ko-KR')}개 처리` : null
  if (build.phase === 'first_batch') return `최신 메일 ${waves.size.toLocaleString('ko-KR')}통 고르는 중${nowText(build)}`
  if (build.phase === 'capture') return `원본 가져오는 중${nowText(build)}`
  if (build.phase === 'rest') return `첫 배치 완료 · 나머지 원본 가져오는 중${nowText(build)}`
  return `배치 ${waves.current.toLocaleString('ko-KR')} / ${waves.total.toLocaleString('ko-KR')} 처리 중${waves.period ? ` · ${waves.period.from} ~ ${waves.period.to} 메일` : ''}${nowText(build)}`
}

// cached: 설정 파일만으로 정해지는 읽기. 설정 버전이 바뀌거나 무언가 고칠 때까지 다시 받지 않는다.
function useRemote<T>(url: string, cached = false) {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState('')
  const load = useCallback((): Promise<T> => cached ? cachedRequest<T>(url) : request<T>(url), [url, cached])
  const refresh = useCallback(async () => {
    try { setData(await load()); setError('') }
    catch (e) { setError(String(e)) }
  }, [load])
  useEffect(() => {
    let cancelled = false
    void load().then((value) => { if (!cancelled) setData(value) }).catch((e: unknown) => { if (!cancelled) setError(String(e)) })
    return () => { cancelled = true }
  }, [load])
  return { data, error, refresh }
}

function bytes(n: number) { return `${(n / 1024 ** 3).toFixed(2)} GB` }
function date(value: string | null) { return value ? new Date(value).toLocaleString('ko-KR') : '아직 읽지 않음' }

type InterpretationBacklog = { remaining_mails: number; estimated_days: number | null }
// stale: 직전 대기 수를 먼저 보이는 중. 서버가 뒤에서 다시 세고 다음 요청부터 새 값을 준다.
type BacklogInfo = { interpretation: InterpretationBacklog; interpretation_stale: boolean }
const RECOUNT_MS = 5_000
type InterpretationWindow = { start: string; end: string }
type InterpretationSchedule = { weekday: InterpretationWindow; weekend: InterpretationWindow }
const INTERPRETATION_SCHEDULE_URL = '/settings/interpretation-schedule'
const WINDOW_GROUPS = [
  { key: 'weekday', label: '평일 (월~금)' },
  { key: 'weekend', label: '주말 (토·일)' },
] as const

function windowText(schedule: InterpretationSchedule | null) {
  if (!schedule) return '설정한 시간대'
  const { weekday, weekend } = schedule
  return `평일 ${weekday.start}~${weekday.end} · 주말 ${weekend.start}~${weekend.end}`
}
// 해석이 왜 아직인지와 바꾸는 곳을 함께 알린다(2026-11-26 e2e: "대기 · 아직 실행하지 않음"만 보였다).
function WindowHint({ window }: { window: InterpretationSchedule | null }) {
  return <>AI 정리 시간대({windowText(window)})에 진행합니다 · 설정 → 일정 → AI 정리 시간대에서 바꿀 수 있습니다 · "지금 AI 정리"로 바로 시작할 수 있습니다</>
}

// 시간대와 상관없이 남은 메일을 모두 AI 정리한다(가져오기 초기화 설계 2절 "지금 AI 정리").
async function startAiNow() {
  const result = await request<{ id: number | null }>('/runs/sync', { ai_now: true })
  return result.id ? `AI 정리를 시작했습니다(#${result.id}). 시간대와 상관없이 남은 메일을 모두 정리합니다. 진행은 가져오기 탭에서 볼 수 있습니다.` : '진행 중인 실행이 이어서 AI 정리합니다.'
}

function AiNowButton({ remaining, onMessage }: { remaining: number; onMessage: (message: string) => void }) {
  const [pending, setPending] = useState(false)
  const run = async () => {
    setPending(true)
    try { onMessage(await startAiNow()) } catch (e) { onMessage(String(e)) }
    finally { setPending(false) }
  }
  return <button disabled={pending || remaining <= 0} title={remaining <= 0 ? 'AI 정리할 메일이 없습니다' : undefined} onClick={() => void run()}>지금 AI 정리</button>
}

function InterpretationWindowPanel() {
  const { data, error, refresh } = useRemote<InterpretationSchedule>(INTERPRETATION_SCHEDULE_URL, true)
  const [input, setInput] = useState<InterpretationSchedule | null>(null)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  const value = input ?? data
  const valid = value && WINDOW_GROUPS.every(({ key }) => {
    const { start, end } = value[key]
    return start && end && start !== end
  })
  const { data: backlog, refresh: refreshBacklog } = useRemote<BacklogInfo>('/sources')
  // 이 화면은 되풀이해 읽지 않으므로, 직전 값을 받았으면 다시 세기가 끝날 즈음 한 번만 더 읽는다.
  const recounting = !!backlog?.interpretation_stale
  useEffect(() => {
    if (!recounting) return
    const timer = window.setTimeout(() => void refreshBacklog(), RECOUNT_MS)
    return () => window.clearTimeout(timer)
  }, [recounting, refreshBacklog])
  const save = async () => {
    if (!valid) return
    setPending(true); setMessage('')
    try {
      await request(INTERPRETATION_SCHEDULE_URL, value)
      await refresh(); setInput(null)
      setMessage('AI 정리 시간대를 저장했습니다. 다음 실행부터 적용합니다.')
    } catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  return <section className="card setup-form"><Titled title="AI 정리 시간대">
    <p>PC의 로컬 시각을 기준으로 최근 메일부터 AI 정리합니다. 끝 시각이 시작보다 이르면 시작한 요일의 시간대가 다음 날까지 이어집니다.</p>
    <p className="hint">시간대 밖에도 "지금 AI 정리"로 남은 메일을 바로 정리할 수 있습니다.</p></Titled>
    <div className="interpretation-window-grid">
      {WINDOW_GROUPS.map(({ key, label }) => {
        const { start = '', end = '' } = value?.[key] ?? {}
        const change = (field: keyof InterpretationWindow, time: string) => {
          if (value) setInput({ ...value, [key]: { ...value[key], [field]: time } })
        }
        return <fieldset key={key} disabled={pending || !data}>
          <legend>{label}</legend>
          <label>시작 시각<input type="time" required value={start} onChange={(e) => change('start', e.target.value)} /></label>
          <label>끝 시각<input type="time" required value={end} onChange={(e) => change('end', e.target.value)} /></label>
          {start && start === end && <p className="error">시작과 끝 시각은 달라야 합니다.</p>}
        </fieldset>
      })}
    </div>
    <div className="actions"><button className="settings-primary" disabled={pending || !data || !valid} onClick={() => void save()}>AI 정리 시간대 저장</button><AiNowButton remaining={backlog?.interpretation.remaining_mails ?? 0} onMessage={setMessage} /></div>
    {(message || error) && <p role="status">{message || error}</p>}
  </section>
}

// 해석 단계가 모두 사내·외부 API일 때 동시에 해석할 항목 수(첨부 설계 "외부 API 동시 해석").
function InterpretationParallelPanel() {
  const { data, error, refresh } = useRemote<{ parallel: number }>('/settings/interpretation-parallel', true)
  const [input, setInput] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  const value = input ?? (data ? String(data.parallel) : '')
  const number = Number(value)
  const valid = Number.isInteger(number) && number >= 1 && number <= 16
  const save = async () => {
    setPending(true); setMessage('')
    try {
      await request('/settings/interpretation-parallel', { parallel: number })
      await refresh(); setInput(null); setMessage('동시 처리 수를 저장했습니다. 진행 중인 AI 정리·등재 판정도 다음 묶음부터 씁니다.')
    } catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  return <section className="card setup-form"><Titled title="외부 API 동시 처리 수">
    <p>AI 정리 단계(이미지·첨부 설명·스레드 카드·메일 요약)가 모두 사내·외부 API 연결을 쓰면 여러 항목을 동시에 정리합니다. 로컬 Ollama를 쓰는 단계가 하나라도 있으면 한 항목씩 합니다. 등재 판정도 사내·외부 API 연결을 쓰면 다음 메일 여러 통을 동시에 판정합니다. 요청 수는 연결의 분당 요청 수 한도를 넘지 않습니다.</p></Titled>
    <label>동시 처리 수(1~32)<input type="number" min={1} max={32} step={1} value={value} disabled={pending || !data} onChange={(e) => setInput(e.target.value)} /></label>
    <div className="actions"><button disabled={pending || !data || !valid} onClick={() => void save()}>동시 처리 수 저장</button></div>
    {(message || error) && <p role="status">{message || error}</p>}
  </section>
}

function PeopleSettingsPanel() {
  const { data, error, refresh } = useRemote<{ detail_min_direct: number; input_chars: number }>('/settings/people', true)
  const [minDirect, setMinDirect] = useState<string | null>(null)
  const [inputChars, setInputChars] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  const minVal = minDirect ?? (data ? String(data.detail_min_direct) : '')
  const charsVal = inputChars ?? (data ? String(data.input_chars) : '')
  const minNum = Number(minVal)
  const charsNum = Number(charsVal)
  const valid =
    Number.isInteger(minNum) && minNum >= 1 && minNum <= 100 &&
    Number.isInteger(charsNum) && charsNum >= 500 && charsNum <= 100000
  const save = async () => {
    setPending(true); setMessage('')
    try {
      await request('/settings/people', { detail_min_direct: minNum, input_chars: charsNum }, undefined, 'PUT')
      await refresh(); setMinDirect(null); setInputChars(null)
      setMessage('인물 카드 설정을 저장했습니다. 다음 해석 차례부터 적용됩니다.')
    } catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  return <section className="card setup-form"><Titled title="인물 카드">
    <p>나에게 직접(받는 사람) 보낸 메일 수가 기준 이상인 사람만 AI로 업무 요약과 스레드 역할을 만듭니다.</p></Titled>
    <label>상세 카드 최소 직접 메일 수(1~100)<input type="number" min={1} max={100} step={1} value={minVal} disabled={pending || !data} onChange={(e) => setMinDirect(e.target.value)} /></label>
    <label>호출당 입력 글자 상한(500~100000)<input type="number" min={500} max={100000} step={500} value={charsVal} disabled={pending || !data} onChange={(e) => setInputChars(e.target.value)} /></label>
    <div className="actions"><button disabled={pending || !data || !valid} onClick={() => void save()}>인물 카드 설정 저장</button></div>
    {(message || error) && <p role="status">{message || error}</p>}
  </section>
}

type ScheduledTask = { kind: string; name: string; registered: boolean; next_run: string | null; last_run: string | null; last_result: string | null; detail?: string }
const TASK_DESCRIPTION: Record<string, string> = { hourly: '1시간마다 · 실행 중인 Outlook에서 새 메일 수집(Outlook 감시 폴더가 없으면 할 일이 없습니다)', nightly: '매일 02:00 · 메일 동기화', morning: '매일 아침 · 판단 요청·자동 제외 수와 동기화 실패 알림' }
// 작업 스케줄러의 내부 이름(mailmgr-해시-종류)은 마우스를 올릴 때만 보인다.
const TASK_NAME: Record<string, string> = { hourly: '1시간 수집', nightly: '야간 동기화', morning: '아침 알림' }

function SchedulePanel({ manage = false, onComplete }: { manage?: boolean; onComplete?: () => Promise<void> }) {
  const { data, error, refresh } = useRemote<{ items: ScheduledTask[]; morning: string }>('/schedule')
  const { data: slot } = useRemote<InterpretationSchedule>(INTERPRETATION_SCHEDULE_URL, true)
  const [morningInput, setMorning] = useState<string | null>(null)
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const morning = morningInput ?? data?.morning ?? '08:30'
  const registered = data?.items.some((task) => task.registered)
  const act = async (action: 'register' | 'unregister') => {
    setPending(true); setMessage('')
    try {
      const result = await request<{ items: { kind: string; name: string; ok: boolean; detail: string }[] }>(`/schedule/${action}`, action === 'register' ? { morning } : {})
      setMessage(result.items.map((item) => `${TASK_NAME[item.kind] ?? item.name}: ${item.ok ? '완료' : item.detail}`).join('\n'))
      await refresh()
    } catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  return <section className="card setup-form"><Titled title="정기 실행 일정">
    <p>로그인해 있을 때 사용자 권한으로 실행합니다. 앱을 닫아도 작업이 실행되며 암호는 저장하지 않습니다. PC가 꺼져 놓친 야간 작업과 아침 알림은 다시 켜면 실행합니다.</p>
    <ul>{Object.entries(TASK_DESCRIPTION).map(([kind, description]) => <li key={kind}>{description}{kind === 'morning' ? ` (${morning})` : ''}</li>)}</ul>
    <p className="hint">매시간 수집이나 동기화가 AI 정리 시간대({windowText(slot)}) 안에 실행되면 정리를 이어서 합니다.</p></Titled>
    {manage && <label>아침 알림 시각<input type="time" value={morning} disabled={pending} onChange={(e) => setMorning(e.target.value)} /></label>}
    <div className="table-scroll"><table className="list"><thead><tr><th>작업</th><th>등록 상태</th><th>다음 실행</th><th>마지막 실행</th><th>마지막 결과</th></tr></thead><tbody>{data?.items.map((task) => <tr key={task.kind}><td title={task.name}>{TASK_NAME[task.kind] ?? task.name}</td><td>{task.registered ? '등록됨' : task.detail ?? '미등록'}</td><td>{task.next_run || '—'}</td><td>{task.last_run || '—'}</td><td>{task.last_result ?? '—'}</td></tr>)}</tbody></table></div>
    <div className="actions">{manage && <><button disabled={pending || !morning} onClick={() => void act('register')}>{registered ? '다시 등록' : '등록'}</button>{!onComplete && <button disabled={pending} onClick={() => void act('unregister')}>해제</button>}</>}<button disabled={pending} onClick={() => void refresh()}>작업 상태 새로고침</button></div>
    {onComplete && <><p className="hint">마치면 메일함으로 이동합니다.{!registered && ' 일정이 없으면 남은 메일은 가져오기 탭의 "지금 동기화"를 눌러야 처리됩니다. 일정은 나중에 설정 → 일정에서도 등록할 수 있습니다.'}</p><div className="actions"><button disabled={pending} onClick={() => void onComplete()}>{registered ? '마치고 메일함으로' : '일정 없이 마치기'}</button></div></>}
    {(message || error) && <p className="result-message" role="status">{message || error}</p>}
  </section>
}

const RECOMMENDED_MODEL = 'nlpai-lab/KURE-v3'
function ModelPicker({ forRebuild = false, onReady }: { forRebuild?: boolean; onReady: (model: string) => void }) {
  const { data, error } = useRemote<{ items: Candidate[] }>('/embedding/candidates')
  const { data: download } = useRemote<Download>('/embedding/download')
  const [selected, setSelected] = useState(RECOMMENDED_MODEL)
  const [folder, setFolder] = useState('')
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const [result, setResult] = useState<Download | null>(null)
  const progress = result ?? download
  useEffect(() => {
    if (progress?.state === 'ready' && progress.model) onReady(progress.model)
  }, [progress, onReady])
  usePoll(
    async (signal) => {
      try {
        const value = await request<Download>('/embedding/download', undefined, signal)
        if (!signal.aborted) setResult(value)
      } catch (e) {
        if (!signal.aborted) setMessage(String(e))
      }
    },
    { enabled: progress?.state === 'downloading', intervalMs: 1000, immediate: false },
  )
  const select = async (model: string) => {
    setPending(true); setMessage(''); onReady('')
    try { setResult(await request<Download>('/embedding/select', { model, for_rebuild: forRebuild })) }
    catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  const candidate = data?.items.find((item) => item.model === selected)
  return <section id={forRebuild ? undefined : 'wizard-model'} className="card setup-form">
    <HintBlock label="모델 고르는 법">
    <p>잘 모르겠으면 권장 모델을 그대로 두고 "선택한 모델 준비 / 내려받기"를 누르세요. 크기는 모델 규모(클수록 정확하지만 느림), 필요 VRAM은 그래픽카드 메모리, MTEB-ko v2는 한국어 검색 성능 점수(높을수록 좋음)입니다.</p>
    <p className="hint">첫 색인을 기록하면 모델이 고정되어 이후 변경할 수 없습니다. 변경할 때는 검색 색인을 처음부터 다시 만들어야 합니다. 모두 1024차원으로 저장합니다.</p></HintBlock>
    <div className="table-scroll"><table className="list"><thead><tr><th>선택</th><th>크기</th><th>필요 VRAM</th><th>MTEB-ko v2</th><th>라이선스</th></tr></thead><tbody>
      {data?.items.map((item) => <tr key={item.model}><td><label><input type="radio" name={forRebuild ? 'rebuild-model' : 'setup-model'} checked={selected === item.model} disabled={!item.available || pending || progress?.state === 'downloading'} onChange={() => { setSelected(item.model); onReady('') }} />{item.name}{item.model === RECOMMENDED_MODEL && ' (권장)'}</label>{!item.available && <small className="error"> VRAM 부족</small>}<div className="reason">{item.speed}</div></td><td>{item.size}</td><td>{item.vram_gb}GB</td><td>{item.score}</td><td>{item.license}</td></tr>)}
    </tbody></table></div>
    <div className="actions"><button disabled={pending || !candidate?.available || progress?.state === 'downloading'} onClick={() => void select(selected)}>선택한 모델 준비 / 내려받기</button></div>
    <label>로컬 모델 폴더<input value={folder} onChange={(e) => setFolder(e.target.value)} placeholder="C:\models\KURE-v3" /></label>
    <div className="actions"><button disabled={!folder.trim() || pending || progress?.state === 'downloading'} onClick={() => void select(folder.trim())}>로컬 폴더 사용</button></div>
    {progress?.model && <p aria-live="polite">{progress.model} · {progress.state === 'ready' ? '준비됨' : progress.state === 'downloading' ? '내려받는 중' : '준비 필요'}</p>}
    {progress?.state === 'downloading' && <div><progress max={progress.total_bytes || 1} value={progress.received_bytes} /><span> {bytes(progress.received_bytes)} / {progress.total_bytes ? bytes(progress.total_bytes) : '전체 크기 확인 중'}</span></div>}
    {(error || message || progress?.error) && <p className="error" role="alert">{message || error || progress?.error}</p>}
  </section>
}

function OfficeSettings({ inWizard = false }: { inWizard?: boolean }) {
  const officeHint = useHint('매크로를 끄고 읽기 전용으로 엽니다. Office 보안 업데이트를 유지하세요. 끄면 문서는 대기로 남습니다.', { original: content => <p className="hint">{content}</p>, className: 'hint', inLabel: true })
  const { data, error, refresh } = useRemote<{ enabled: boolean; available: Record<string, boolean>; pending: number; detected_types: Record<string, number> }>('/settings/office')
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  const save = async (enabled: boolean) => {
    setPending(true); setMessage('')
    try { await request('/settings/office', { enabled }); await refresh() }
    catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  return <section className="card"><h3>Office 보안 문서</h3>
    {data && <>{!inWizard && <p>{Object.entries(data.available).map(([name, available]) => `${({ word: 'Word', excel: 'Excel', powerpoint: 'PowerPoint' })[name] ?? name}: ${available ? '사용 가능' : '미설치'}`).join(' · ')}</p>}
      <label><input type="checkbox" disabled={pending} checked={data.enabled} onChange={(e) => void save(e.target.checked)} />사내 보안 문서를 Office로 열기{officeHint.toggle}{officeHint.folded && officeHint.text}</label>
      {!officeHint.folded && officeHint.text}
      {data.pending > 0 && <p>Office로 열 문서 {data.pending.toLocaleString('ko-KR')}개</p>}
      {Object.keys(data.detected_types).length > 0 && <details><summary>판별한 문서 유형</summary><p>{Object.entries(data.detected_types).map(([type, count]) => `${type}: ${count}개`).join(' · ')}</p></details>}</>}
    {(error || message) && <p className="error" role="alert">{message || error}</p>}
  </section>
}

const SKIP_GROUPS: { label: string; exts: string[] }[] = [
  { label: '이미지', exts: ['png', 'jpg', 'jpeg', 'gif', 'bmp', 'tif', 'tiff'] },
  { label: '그 밖', exts: ['pdf', 'xlsx', 'xls', 'xlsm', 'csv', 'docx', 'doc', 'pptx', 'ppt', 'txt', 'log'] },
  { label: '압축', exts: ['zip', '7z', 'tar', 'gz', 'tgz'] },
]
const PRESET_SKIP_EXTS = new Set(SKIP_GROUPS.flatMap((group) => group.exts))

function AttachmentFilterSettings() {
  const { data, error } = useRemote<{ skip_extensions: string[]; counts: Record<string, number> }>('/settings/attachments')
  const [selected, setSelected] = useState<string[] | null>(null)
  const [custom, setCustom] = useState<string | null>(null)
  const [counts, setCounts] = useState<Record<string, number> | null>(null)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  const [saveError, setSaveError] = useState('')

  const activeSelected = selected ?? (data ? data.skip_extensions.filter((ext) => PRESET_SKIP_EXTS.has(ext)) : [])
  const activeCustom = custom ?? (data ? data.skip_extensions.filter((ext) => !PRESET_SKIP_EXTS.has(ext)).join(', ') : '')
  const activeCounts = counts ?? data?.counts ?? {}

  const toggle = (ext: string, checked: boolean) => {
    const next = checked ? [...new Set([...activeSelected, ext])] : activeSelected.filter((item) => item !== ext)
    setSelected(next)
    setMessage('')
    setSaveError('')
  }

  const save = async () => {
    setPending(true); setMessage(''); setSaveError('')
    const extra = activeCustom
      .split(/[\s,;]+/)
      .map((item) => item.trim().replace(/^\.+/, '').toLowerCase())
      .filter(Boolean)
    const combined = [...new Set([...activeSelected, ...extra])].sort()
    try {
      const result = await request<{
        skip_extensions: string[]
        counts: Record<string, number>
        newly_skipped: number
        reopened: number
      }>('/settings/attachments', { skip_extensions: combined }, undefined, 'PUT')
      setSelected(result.skip_extensions.filter((ext) => PRESET_SKIP_EXTS.has(ext)))
      setCustom(result.skip_extensions.filter((ext) => !PRESET_SKIP_EXTS.has(ext)).join(', '))
      setCounts(result.counts)
      setMessage(
        `다음 가져오기·색인 때 적용 · 새로 빠지는 파일 ${result.newly_skipped.toLocaleString('ko-KR')}개 · 다시 처리할 파일 ${result.reopened.toLocaleString('ko-KR')}개`
      )
    } catch (e) {
      setSaveError(String(e))
    } finally {
      setPending(false)
    }
  }

  const otherCounts = Object.entries(activeCounts).filter(([ext]) => !PRESET_SKIP_EXTS.has(ext))

  return <section className="card"><h3>색인에서 뺄 첨부 형식</h3>
    <p className="hint">뺀 형식은 글자 뽑기·AI 정리·내용 색인을 건너뜁니다. 파일 이름 검색과 내려받기, 본문 이미지는 그대로 남습니다.</p>
    {data && <>
      <div className="ext-groups">{SKIP_GROUPS.map((group) => <fieldset key={group.label}>
        <legend>{group.label}</legend>
        <div className="ext-grid">{group.exts.map((ext) => {
          const count = activeCounts[ext] ?? 0
          return <label key={ext} className="ext-item">
            <input type="checkbox" disabled={pending} checked={activeSelected.includes(ext)} onChange={(e) => toggle(ext, e.target.checked)} />
            <span>{ext}{count > 0 && <small className="muted"> ({count.toLocaleString('ko-KR')})</small>}</span>
          </label>
        })}</div>
      </fieldset>)}</div>
      <label className="ext-custom">그 밖의 확장자 직접 입력(쉼표·공백 구분)
        <input type="text" disabled={pending} value={activeCustom} placeholder="예: dwg, step, bin" onChange={(e) => { setCustom(e.target.value); setMessage(''); setSaveError('') }} />
      </label>
      {otherCounts.length > 0 && <details><summary>현재 데이터의 다른 확장자 수</summary><p className="muted">{otherCounts.map(([ext, count]) => `${ext}: ${count.toLocaleString('ko-KR')}개`).join(' · ')}</p></details>}
      <div className="actions"><button type="button" disabled={pending} onClick={() => void save()}>저장</button></div>
    </>}
    {message && <p role="status" className="result-message">{message}</p>}
    {(error || saveError) && <p className="error" role="alert">{saveError || error}</p>}
  </section>
}

function Environment() {
  const { data, error, refresh } = useRemote<{ items: { name: string; status: string; detail: string }[] }>('/setup/env')
  return <section className="card"><p>문제 항목이 있어도 다음 단계로 갈 수 있습니다. 가져오기 전에 안내에 따라 환경을 준비하세요.</p>
    {!data && !error && <p>환경 확인 중…</p>}{data?.items.map((item) => <div key={item.name} className="env-item"><strong>{item.name} · {({ ok: '정상', warning: '주의', problem: '문제' })[item.status]}</strong><p className={item.status === 'problem' ? 'error' : 'muted'}>{item.detail}</p></div>)}
    {error && <p className="error">{error}</p>}<div className="actions"><button onClick={() => void refresh()}>다시 점검</button></div>
  </section>
}

export function SourcesView({ onHasSources, showBuilds = true }: { onHasSources?: (has: boolean) => void; showBuilds?: boolean }) {
  const { data, error, refresh } = useRemote<BacklogInfo & { items: Source[]; office_pending: number }>('/sources')
  const { data: slot } = useRemote<InterpretationSchedule>(INTERPRETATION_SCHEDULE_URL, true)
  const [paths, setPaths] = useState('')
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const [tree, setTree] = useState<Folder[]>([])
  const [checked, setChecked] = useState<string[]>([])
  const [buildRevision, setBuildRevision] = useState(0)
  useEffect(() => { if (data) onHasSources?.(data.items.some((s) => s.status !== 'unregistered')) }, [data, onHasSources])
  const act = async (action: () => Promise<void>) => {
    setPending(true); setMessage('')
    try { await action(); await refresh(); setBuildRevision((value) => value + 1) } catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  const add = (values: string[]) => act(async () => {
    const result = await request<{ items: { path: string; status: string; detail?: string }[] }>('/sources/pst', { paths: values })
    setMessage(result.items.map((item) => `${item.path.split(/[\\/]/).pop()}: ${STATE[item.status] ?? item.status}${item.detail ? ` · ${item.detail}` : ''}`).join('\n'))
    // 추가하지 못한 경로만 입력 칸에 남긴다(2026-11-26 e2e: 같은 긴 경로가 입력 칸·결과·표에 세 번 보였다).
    setPaths(result.items.filter((item) => item.status === 'error').map((item) => item.path).join('\n'))
  })
  const loadFolders = () => act(async () => {
    const result = await request<{ items: Folder[] }>('/outlook/folders', {})
    setTree(result.items); setChecked(result.items.filter((f) => f.default).map((f) => f.entry_id))
  })
  return <>
    {showBuilds && !!data?.office_pending && <p role="status">Office로 열 문서 {data.office_pending.toLocaleString('ko-KR')}개</p>}
    {showBuilds && !!data?.interpretation?.remaining_mails && <div className="actions"><p role="status">AI 정리 대기 {data.interpretation.remaining_mails.toLocaleString('ko-KR')}통{data.interpretation_stale && <small className="muted"> (다시 세는 중)</small>}{data.interpretation.estimated_days != null && ` · 지금 속도로 약 ${data.interpretation.estimated_days}일`} · <WindowHint window={slot} /></p><AiNowButton remaining={data.interpretation.remaining_mails} onMessage={(text) => { setMessage(text); setBuildRevision((value) => value + 1) }} /></div>}
    {showBuilds && <><section className="card"><h3>메일 동기화</h3><p>Outlook을 필요하면 창 없이 실행해 감시 폴더를 동기화하고 검색 색인을 갱신합니다. AI 정리는 AI 정리 시간대 안에서 하고, "지금 AI 정리"로 바로 할 수도 있습니다.</p><div className="actions"><button disabled={pending} onClick={() => void act(async () => { const result = await request<{ id: number | null }>('/runs/sync', {}); setMessage(result.id ? `동기화 #${result.id}를 요청했습니다. 진행 중인 같은 요청은 한 번만 처리합니다.` : '이번 요청은 건너뛰었습니다.') })}>지금 동기화</button></div><p className="hint">정기 실행 일정은 설정 → 일정에서 등록하고 확인합니다.</p></section></>}
    <section id="wizard-pst" className="card setup-form"><h3>PST 파일 추가</h3><p className="muted">원본 PST는 읽기만 합니다. Outlook이 사용하는 파일은 대기하며, 같은 PST는 경로가 달라도 중복으로 가져오지 않습니다.</p>{showBuilds && <StartDateNote />}
      <label>파일 경로(한 줄에 하나)<textarea value={paths} onChange={(e) => setPaths(e.target.value)} placeholder="C:\mail\archive.pst" /></label>
      <div className="actions"><button disabled={pending} onClick={() => void act(async () => { const result = await request<{ paths: string[] }>('/sources/pst/browse', {}); setPaths(result.paths.join('\n')) })}>찾아보기…</button><button disabled={pending || !paths.trim()} onClick={() => void add(paths.split(/\r?\n/).map((p) => p.trim().replace(/^"|"$/g, '')).filter(Boolean))}>PST 추가</button><button disabled={pending} onClick={() => void refresh()}>목록 새로고침</button></div>
      {pending && <p aria-live="polite">처리 중… 파일 열기 창이 열렸다면 파일을 고르거나 취소하세요.</p>}
      {(message || error) && <p className="result-message" role="status">{message || error}</p>}
    </section>
    {!!data?.items.length && <>{data.items.some((source) => source.kind === 'pst' && source.status !== 'unregistered') && <p className="muted">Outlook 대체 PST는 Outlook 규칙으로 메일함을 복사해 두는 PST만 선택하세요. Outlook 동기화에 실패했을 때 이 PST를 읽습니다.</p>}
    <div className="table-scroll"><table className="list"><thead><tr><th>가져올 곳</th><th>경로 / 감시 폴더</th><th>상태</th><th>메일 수</th><th>마지막 읽은 시각</th><th>관리</th></tr></thead><tbody>{data?.items.map((source) => <tr key={source.id}><td>{source.display_name}<div className="reason">{source.kind === 'pst' ? 'PST' : 'Outlook'}</div>{source.kind === 'pst' && source.status !== 'unregistered' && <label><input type="checkbox" checked={source.fallback} disabled={pending} onChange={(e) => { const enabled = e.target.checked; void act(async () => { await request(`/sources/${source.id}/fallback`, { enabled }) }) }} />Outlook 대체 PST</label>}</td><td className="path">{source.path ?? `${source.folder_count}개 폴더`}</td><td>{STATE[source.status]}</td><td>{source.mail_count}통</td><td>{date(source.last_scan_at)}</td><td><div className="actions">{source.status === 'pending_locked' && source.path && <button disabled={pending} onClick={() => void add([source.path!])}>지금 다시 시도</button>}{source.status !== 'unregistered' && <button disabled={pending} onClick={() => void act(async () => { await request(`/sources/${source.id}/unregister`, {}); setMessage('등록을 해제했습니다. 메일과 검색 색인은 유지됩니다.') })}>등록 해제</button>}</div></td></tr>)}</tbody></table></div></>}
    <section id="wizard-outlook" className="card setup-form"><h3>Outlook 감시 폴더</h3><p className="muted">불러오기를 누르면 Outlook을 필요할 때 자동 실행합니다. 폴더 이름·경로·메일 수만 읽습니다.</p><div className="actions"><button disabled={pending} onClick={() => void loadFolders()}>Outlook 폴더 불러오기</button></div>
      {tree.map((folder) => <label key={`${folder.store_id}:${folder.entry_id}`} style={{ paddingLeft: `${folder.depth * 20}px` }}><input type="checkbox" checked={checked.includes(folder.entry_id)} disabled={!folder.selectable || pending} onChange={(e) => setChecked(e.target.checked ? [...checked, folder.entry_id] : checked.filter((id) => id !== folder.entry_id))} />{folder.name} · {folder.count}통 <small className="muted">{folder.path}</small>{folder.pst && folder.depth === 0 && <small className="hint"> · PST 파일(Outlook에 연결됨) · 메일이 많으면 처음 가져오기가 오래 걸립니다</small>}</label>)}
      {tree.length > 0 && <p className="muted" role="status">선택한 폴더 {checked.length}개 · 메일 {tree.filter((f) => checked.includes(f.entry_id)).reduce((sum, f) => sum + f.count, 0)}통</p>}
      {tree.length > 0 && <div className="actions"><button disabled={pending || !checked.length} onClick={() => void act(async () => { await request('/sources/outlook', { folders: tree.filter((f) => checked.includes(f.entry_id)) }); setMessage('감시 폴더를 등록했습니다.') })}>선택한 폴더 등록</button></div>}
    </section>
    {showBuilds && <BuildProgress key={buildRevision} onUpdate={refresh} recounting={!!data?.interpretation_stale} />}
  </>
}

function Failures({ build, onChange }: { build: Build; onChange: () => Promise<void> }) {
  const { data, error } = useRemote<{ items: Failure[] }>(`/builds/${build.id}/failures`)
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const retry = async (stepId: number) => {
    setPending(true)
    try { await request(`/builds/${build.id}/retry`, { step_id: stepId }); setMessage('실패 항목 재시도를 대기열에 넣었습니다.'); await onChange() }
    catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  return <details><summary>실패 항목 {build.steps.reduce((sum, s) => sum + s.failures, 0)}개 보기</summary>{data?.items.map((item) => <p key={item.id}>{item.label} · {item.error} ({item.attempts}회)</p>)}<div className="actions">{[...new Set(data?.items.map((f) => f.step_id))].map((sid) => <button key={sid} disabled={pending || !['done', 'failed'].includes(build.state)} onClick={() => void retry(sid)}>{STAGE[build.steps.find((s) => s.id === sid)?.kind ?? '']} 실패 항목 다시 시도</button>)}</div>{(message || error) && <p role="status">{message || error}</p>}</details>
}

// 1시간 작업이 하루 24개씩 쌓이므로 가장 최근 빌드와 손볼 것(진행 중·일시정지·실패·실패 항목)만 펼친다.
const HISTORY_LIMIT = 20
function expanded(build: Build, index: number) {
  return index === 0 || !['done', 'cancelled'].includes(build.state) || build.steps.some((st) => st.failures > 0)
}

const STAGE_STATE: Record<string, string> = { queued: '대기', running: '진행', partial: '일부 완료', done: '완료', failed: '오류' }

const SOURCES_REFRESH_MAX_MS = 30_000

type BuildCurrent = {
  items: Build[]
  stages?: StageProgress[]
  recent_errors?: { time: string; summary: string; stage?: string | null }[]
  hourly_skipped: { count: number; last_at: string; build_id: number } | null
}

export function BuildProgress({ onDone, onStarted, onUpdate, recounting = false, initial = false }: { onDone?: () => void; onStarted?: () => void; onUpdate?: () => Promise<void>; recounting?: boolean; initial?: boolean }) {
  const { data: slot } = useRemote<InterpretationSchedule>(INTERPRETATION_SCHEDULE_URL, true)
  const [data, setData] = useState<BuildCurrent | null>(null)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const pollingMs = data?.items.some(build => ['queued', 'running'].includes(build.state)) ? 1000 : 5000
  const [cancelId, setCancelId] = useState<number | null>(null)
  const older = data?.items.filter((build, index) => !expanded(build, index)) ?? []
  const refresh = usePoll(
    async (signal) => {
      try {
        const value = await request<BuildCurrent>('/builds/current', undefined, signal)
        if (!signal.aborted) {
          setData(value)
          setError('')
        }
      } catch (e) {
        if (!signal.aborted) setError(String(e))
      }
    },
    { intervalMs: pollingMs },
  )
  useEffect(() => { if (data?.items.some((b) => b.kind === 'initial' && (b.state === 'done' || b.usable))) onDone?.() }, [data, onDone])
  useEffect(() => { if (data?.items.some((b) => b.kind === 'initial')) onStarted?.() }, [data, onStarted])
  // /sources는 응답마다 부르지 않고 빌드 상태 묶음(id:state)이 바뀌었거나 30초가 지났을 때만 다시 읽는다.
  const buildStates = data?.items.map(build => `${build.id}:${build.state}`).join(',')
  // 직전 대기 수를 받았으면 다시 세기가 끝날 즈음 다시 읽는다. 실행 중에는 커밋이 이어져 늘 직전 값이므로 그대로 30초.
  const sourcesMaxMs = recounting && pollingMs === 5000 ? RECOUNT_MS : SOURCES_REFRESH_MAX_MS
  const lastBuildStates = useRef<string | undefined>(undefined)
  const lastSourcesUpdateAt = useRef(0)
  useEffect(() => {
    if (!data || buildStates === undefined) return
    const now = Date.now()
    if (lastBuildStates.current === undefined) {
      lastBuildStates.current = buildStates
      lastSourcesUpdateAt.current = now
      return
    }
    if (buildStates !== lastBuildStates.current || now - lastSourcesUpdateAt.current >= sourcesMaxMs) {
      lastBuildStates.current = buildStates
      lastSourcesUpdateAt.current = now
      void onUpdate?.()
    }
  }, [data, buildStates, onUpdate, sourcesMaxMs])
  // 빌드가 시작·종료되면 위쪽 상태 표시가 5초 주기를 기다리지 않고 바로 다시 읽는다.
  const activeIds = data?.items.filter(build => ['queued', 'running', 'paused'].includes(build.state)).map(build => `${build.id}:${build.state}`).join(',')
  useEffect(() => { if (activeIds !== undefined) refreshHealth() }, [activeIds])
  const act = async (url: string, body: unknown) => {
    setPending(true); setMessage('')
    try { await request(url, body); await refresh() } catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  const notStarted = initial && !!data && !data.items.some((b) => b.kind === 'initial' && (b.state !== 'cancelled' || b.usable))
  // 처음 가져오기의 나머지 원본 가져오기 중에는 처리 단계 줄의 수가 멈춘다(2026-12-03 사용자 보고).
  const resting = !!data?.items.some((b) => b.phase === 'rest' && ['queued', 'running', 'paused'].includes(b.state))
  return <section id="build-progress" className="card"><h3>가져오기 및 검색 색인 진행</h3>
    {notStarted && <><p>최신 메일 200통부터 가져와 검색까지 준비하면 바로 쓸 수 있습니다. 나머지 메일은 같은 실행과 이후 정기 실행이 이어서 처리합니다.</p><div className="actions"><button disabled={pending} onClick={() => void act('/builds', { kind: 'initial' })}>처음 가져오기 시작</button></div><details><summary>자세한 처리 순서</summary><p className="hint">모든 PST·Outlook 폴더에서 메일 날짜만 먼저 훑어 최신 메일 200통만 본문까지 가져오고, 검색까지 준비하면 바로 쓸 수 있습니다. 처리 중 인용에서 되살린 이전 메일 등이 남았는데 앞서 고른 메일과 합쳐 200통 이내이면 같은 실행에서 이어 처리합니다. 그다음 같은 실행이 나머지 원본을 가져오고 처음 가져오기를 마칩니다. 나머지 메일의 처리는 다음 정기 실행(매시간·02:00·지금 동기화)이 이어서 합니다. AI 정리(이미지·첨부 설명·메일 요약)는 <WindowHint window={slot} />.</p></details></>}
    {!notStarted && <><div className="build-table-scroll"><table aria-label="가져오기 단계 진행" className="build-table"><thead><tr><th>단계</th><th>상태</th><th>이번 빌드 처리 수</th><th>누적 처리 수</th><th>마지막 실행 시각</th><th>오류</th></tr></thead>
      <tbody>{data?.stages?.map(stage => { const waiting = stage.kind === 'interpretation.recent' && !['running', 'failed'].includes(stage.state) && (stage.deferred || !stage.last_at); return <tr key={stage.kind}><th scope="row">{STAGE[stage.kind] ?? stage.kind}</th><td>{stage.rate_wait_seconds != null ? `요청 한도 대기 ${stage.rate_wait_seconds}초` : waiting ? `AI 정리 시간대(${windowText(slot)}) 대기` : STAGE_STATE[stage.state] ?? '대기'}</td><td>{stage.processed.toLocaleString('ko-KR')}</td><td>{stage.cumulative.toLocaleString('ko-KR')}</td><td>{stage.last_at ? date(stage.last_at) : '아직 실행하지 않음'}</td><td>{stage.error ?? '—'}</td></tr> })}</tbody>
    </table></div>
    {resting && <p className="hint" role="status">지금은 나머지 원본을 저장만 합니다. 정규화부터 검색 색인까지는 다음 정기 실행(매시간·02:00·지금 동기화)이 처리하므로 그 줄의 수는 이 동안 늘지 않습니다.</p>}
    <p className="hint">PST 가져오기·Outlook 전체 읽기는 훑은 항목 수(시작일 밖·이미 가져온 메일 포함), 정규화는 원본 메일 수입니다. 등재 판정·메일 Markdown·검색 색인에는 인용 속에서 되살린 이전 메일과 첨부도 들어가 수가 더 큽니다.</p></>}
    {!notStarted && <details open={!!data?.recent_errors?.length}><summary>최근 오류(최대 20줄)</summary><ol className="recent-build-errors">{data?.recent_errors?.slice(0, 20).map((item, index) => <li key={index}>{date(item.time)} · {item.summary}{item.stage ? ` · ${STAGE[item.stage] ?? item.stage}` : ''}</li>)}</ol>{!data?.recent_errors?.length && <p className="muted">최근 오류가 없습니다.</p>}</details>}
    {data?.hourly_skipped && <p role="status">1시간 수집 {data.hourly_skipped.count}회 건너뜀 · 마지막 {date(data.hourly_skipped.last_at)} · 빌드 #{data.hourly_skipped.build_id}이(가) 끝나지 않음(재개·다시 시도하면 이어서 수집)</p>}
    {!initial && !data?.items.length && <p className="muted">아직 실행한 빌드가 없습니다.</p>}
    {data?.items.filter((build, index) => expanded(build, index)).map((build) => <div key={build.id} className="build-item"><h4>#{build.id} {BUILD_KIND[build.kind]} · {STATE[build.state]}</h4>
      {waveLine(build) && <p role="status">{waveLine(build)}</p>}
      {build.gpu_waiting && <p role="status">GPU 메모리 대기(필요 {build.gpu_waiting.required_gb.toFixed(1)} GB · 사용 가능 {build.gpu_waiting.available_gb.toFixed(1)} GB)</p>}
      {build.pause_reason === 'gpu_busy' && <p className="hint" role="status">GPU 메모리 부족으로 일시정지했습니다. 다음 정기 실행이나 재개 버튼으로 같은 배치부터 이어 합니다.</p>}
      {build.pause_reason === 'user_active' && <p className="hint" role="status">사용 중 · 가져오기 일시중지. 마지막 사용 10분 뒤 자동 재개합니다.</p>}
      {!!build.office_pending && <p role="status">Office로 열 문서 {build.office_pending.toLocaleString('ko-KR')}개</p>}
      {build.usable && <p role="status">바로 쓸 수 있음 · 메일 {build.searchable_mails ?? 0}통 검색 가능(인용에서 되살린 이전 메일 포함){!['done', 'cancelled'].includes(build.state) ? ` · 나머지 처리는 ${build.state === 'paused' ? '일시정지' : build.state === 'failed' ? '실패 · 재개 필요' : '배경에서 진행 중'}` : (build.remaining_mails ?? 0) > 0 ? ` · 아직 처리하지 않은 메일 ${(build.remaining_mails ?? 0).toLocaleString('ko-KR')}통(되살린 이전 메일 포함)은 정기 실행${initial ? '(다음 단계에서 등록)' : ''}이나 가져오기 탭의 "지금 동기화"로 이어서 처리합니다` : ''}</p>}
      {build.usable && initial && <p className="hint">가져올 곳 확인의 수는 PST 안 원본 메일 수입니다. 검색 가능·아직 처리하지 않은 수에는 인용 속에서 되살린 이전 메일도 들어가 합이 맞지 않을 수 있습니다.</p>}
      {build.steps.some((step) => step.kind === 'interpretation.recent' && step.result.deferred) && <p className="hint" role="status">이번 실행은 AI 정리를 미뤘습니다. <WindowHint window={slot} /></p>}
      {build.error && <p className="error">{build.error}</p>}
      {build.steps.filter(step => step.result.path).map(step => <p key={step.id} className="muted">{STAGE[step.kind] ?? step.kind} · {RUN_RESULT[step.result.path ?? ''] ?? step.result.path}{step.source_name && ` · ${step.source_name}`}</p>)}
      {build.cancelling && <p className="hint" role="status">처리 중인 항목을 마치면(최대 5초) 취소합니다</p>}
      {build.pausing && ['queued', 'running'].includes(build.state) && <p className="hint" role="status">처리 중인 항목을 마치면(최대 5초) 멈춥니다. 잠시만 기다려 주세요.</p>}<div className="actions">{['queued', 'running'].includes(build.state) && <button disabled={pending || build.pausing || build.cancelling} onClick={() => void act(`/builds/${build.id}/pause`, {})}>{build.pausing ? '일시정지하는 중…' : '일시정지'}</button>}{['paused', 'failed'].includes(build.state) && <button disabled={pending || build.cancelling} onClick={() => void act(`/builds/${build.id}/resume`, {})}>{build.state === 'failed' ? '실패 단계부터 다시 시도' : '재개'}</button>}{build.kind !== 'rebuild_index' && ['queued', 'running', 'paused', 'failed'].includes(build.state) && <button disabled={pending || build.cancelling} onClick={() => setCancelId(build.id)}>{build.cancelling ? '취소하는 중…' : '이번 실행 취소'}</button>}</div>
      {cancelId === build.id && !build.cancelling && ['queued', 'running', 'paused', 'failed'].includes(build.state) && <div role="group" aria-label="이번 실행 취소 확인"><p>취소할까요? 처리한 메일은 남고 남은 메일은 다음 정기 실행이 이어 처리합니다</p><div className="actions"><button disabled={pending} onClick={() => { setCancelId(null); void act(`/builds/${build.id}/cancel`, {}) }}>취소 확정</button><button disabled={pending} onClick={() => setCancelId(null)}>돌아가기</button></div></div>}
      {build.steps.some((s) => s.failures > 0) && <Failures key={`${build.id}-${build.steps.reduce((n, s) => n + s.failures, 0)}`} build={build} onChange={refresh} />}
    </div>)}
    {older.length > 0 && <details><summary>지난 빌드 {older.length}개</summary><ul className="build-history">{older.slice(0, HISTORY_LIMIT).map((build) => <li key={build.id}>#{build.id} {BUILD_KIND[build.kind]} · {STATE[build.state]} · {build.steps.reduce((n, st) => n + (st.progress_done ?? 0), 0)}건 처리 · 실패 {build.steps.reduce((n, st) => n + st.failures, 0)}</li>)}</ul></details>}
    {(message || error) && <p className="error" role="alert">{message || error}</p>}
  </section>
}

type Condition = { label: string; done: boolean; target?: string }
// 마법사 "다음"이 켜지려면 무엇이 남았는지(가져오기 초기화 설계 3절). 남은 조건을 누르면 그 칸으로 간다.
function NextChecklist({ items }: { items: Condition[] }) {
  const go = (target?: string) => { if (target) document.getElementById(target)?.scrollIntoView({ behavior: 'smooth', block: 'start' }) }
  // 조건을 다 채웠으면 한 줄로 줄여 띠가 내용을 덜 가리게 한다(재점검 새 02).
  if (items.every((item) => item.done)) return <section id="wizard-next-conditions" className="card wizard-next" aria-label="다음으로 가려면"><p>{items.length === 0 ? '바로 다음으로 갈 수 있습니다(문제 항목이 있어도 됩니다).' : <><span aria-hidden="true">✓</span> 조건을 모두 채웠습니다 · "다음"을 누르세요</>}</p></section>
  return <section id="wizard-next-conditions" className="card wizard-next" aria-label="다음으로 가려면"><h4>다음으로 가려면</h4>
    {<ul className="wizard-conditions">{items.filter((item) => !item.done).map((item) => <li key={item.label} className="todo">
      <span aria-hidden="true">○</span> {item.target ? <button type="button" className="link" onClick={() => go(item.target)}>{item.label}</button> : item.label}<span className="sr-only"> (남음)</span></li>)}</ul>}
  </section>
}

const STEPS = ['환경 점검', '임베딩 모델', 'LLM 연결', '가져올 곳', '처음 가져오기', '일정 등록']
export function SetupWizard({ setup, onCompleted }: { setup: Setup; onCompleted: () => Promise<void> }) {
  const [step, setStep] = useState(setup.current_step)
  const [ready, setReady] = useState('')
  const [tested, setTested] = useState(setup.ollama_tested)
  const [llmRevision, setLlmRevision] = useState(0)
  const [hasSources, setHasSources] = useState(false)
  const [startDateReady, setStartDateReady] = useState(false)
  const [done, setDone] = useState(setup.current_step === 6)
  const [started, setStarted] = useState(setup.current_step >= 5)
  const [message, setMessage] = useState('')
  const loaded = useCallback(() => setDone(true), [])
  const began = useCallback(() => setStarted(true), [])
  const nextAllowed = step === 1 || step === 2 && (!!ready || setup.model_locked) || step === 3 && tested || step === 4 && hasSources && startDateReady || step === 5 && done
  const conditions: Record<number, Condition[]> = {
    1: [],
    2: [{ label: '임베딩 모델 준비("선택한 모델 준비 / 내려받기" 또는 로컬 폴더 사용)', done: !!ready || setup.model_locked, target: 'wizard-model' }],
    3: [{ label: `ollama "연결 시험"에서 ${REQUIRED_OLLAMA_MODELS.join(', ')} 성공(나머지는 선택 사항)`, done: tested, target: 'wizard-ollama' }],
    4: [{ label: 'PST 또는 Outlook 폴더 하나 이상 등록', done: hasSources, target: 'wizard-pst' }, { label: '가져오기 시작일 설정 확인', done: startDateReady }],
    5: [{ label: '처음 가져오기 시작', done: started, target: 'build-progress' }, { label: '첫 배치 검색 준비', done, target: 'build-progress' }],
  }
  const finish = async () => {
    try { await request('/setup/complete', {}); await onCompleted() } catch (e) { setMessage(String(e)) }
  }
  return <><ol className="wizard-steps">{STEPS.map((name, n) => <li key={name} className={step === n + 1 ? 'active' : ''}>{n + 1}. {name}</li>)}</ol><h3>{step}. {STEPS[step - 1]}</h3>
    {step === 1 && <><Environment /><OfficeSettings inWizard /><AttachmentFilterSettings /></>}
    {step === 2 && (setup.model_locked ? <p className="hint">고정된 모델: {setup.embedding_model}</p> : <ModelPicker onReady={setReady} />)}
    {step === 3 && <><Connections onTested={setTested} onSaved={() => setLlmRevision(r => r + 1)} /><QaStageModels revision={llmRevision} title="질문 단계 모델" intro="질문 탭이 쓸 모델을 고릅니다(선택 사항). 사내·외부 연결을 등록하고 시험에 성공한 모델을 고르면 질문 단계 여덟 개가 모두 그 모델을 씁니다. 고르지 않으면 로컬 기본 모델을 씁니다." /><StageGroupModels revision={llmRevision} /></>}
    {step === 4 && <><SourcesView showBuilds={false} onHasSources={setHasSources} /><StartDatePanel inWizard onReadyChange={setStartDateReady} /></>}
    {step === 5 && <BuildProgress initial onDone={loaded} onStarted={began} />}
    {step === 5 && started && !done && <details className="card"><summary>정기 실행 먼저 등록</summary><p className="hint">처음 가져오기가 끝나기 전에 등록해도 됩니다. 정기 실행은 진행 중인 가져오기와 겹치지 않게 차례를 기다립니다.</p><SchedulePanel manage /></details>}
    {step === 6 && <SchedulePanel manage onComplete={finish} />}
    {message && <p className="error">{message}</p>}{step < 6 && <div className="wizard-footer"><NextChecklist items={conditions[step] ?? []} /><div className="actions wizard-actions">{step > 1 && !started && <button onClick={() => setStep(step - 1)}>이전</button>}<button disabled={!nextAllowed} aria-describedby="wizard-next-conditions" onClick={() => setStep(step + 1)}>다음</button></div></div>}
  </>
}

function ConfigErrors({ showPath }: { showPath: boolean }) {
  const [status, setStatus] = useState<{ config_dir: string; errors: { file: string; line: number; message: string }[] } | null>(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let disposed = false
    // 설정 버전이 바뀔 때만 서버에 다시 묻는다(5초마다 부르지만 그 사이에는 기억한 값).
    const refresh = () => cachedRequest<{ config_dir: string; errors: { file: string; line: number; message: string }[] }>('/settings/config').then(data => {
      if (!disposed) { setStatus(data); setFailed(false) }
    }).catch(() => { if (!disposed) setFailed(true) })
    void refresh()
    const timer = window.setInterval(() => void refresh(), 5000)
    return () => { disposed = true; window.clearInterval(timer) }
  }, [])
  if (!status?.errors.length && !showPath && !failed) return null
  return <section id="config-errors" className="card" aria-label="설정 파일 상태">
    <h3>설정 파일</h3>
    {failed && <p role="alert">설정 파일 상태를 읽지 못했습니다. 잠시 후 자동으로 다시 확인합니다.</p>}
    {!status && !failed && <p>설정 파일 상태를 확인하고 있습니다.</p>}
    {status && <p>설정 폴더: <code>{status.config_dir}</code></p>}
    {status && (status.errors.length ? <>
      <p role="alert">설정 파일 오류 · 마지막 정상값 또는 기본값으로 동작합니다. 파일을 고친 뒤 다시 저장하세요.</p>
      <ul>{status.errors.map(error => <li key={error.file}><code>{error.file}</code> · {error.line}줄 · {error.message}</li>)}</ul>
    </> : !failed && <p className="muted">설정 파일 오류가 없습니다.</p>)}
  </section>
}

export function SettingsView() {
  const [tab, setTab] = useState<SettingsTab>('일반')
  const [profileOpened, setProfileOpened] = useState(false)
  const select = (next: SettingsTab) => {
    // 설정 안에서 다른 항목을 확인해도 프로필 입력은 남긴다.
    if (next === '프로필') setProfileOpened(true)
    setTab(next)
  }
  return <FoldedHints>
    <div className="settings-layout">
      <SettingsNav tab={tab} onSelect={select} />
      <div id="settings-content" className="settings-content" role="tabpanel" aria-label={tab}>
        <SettingsIntro tab={tab} />
        <ConfigErrors showPath={tab === '데이터 관리'} />
        {tab === '일반' && <><MailboxSettings /><QaModeSwitch /><StartDatePanel /><OfficeSettings /><AttachmentFilterSettings /></>}
        {profileOpened && <div hidden={tab !== '프로필'}><ProfileCard /></div>}
        {tab === '일정' && <><InterpretationWindowPanel /><SchedulePanel manage /></>}
        {tab === 'LLM 단계' && <LlmSettings />}
        {tab === '에이전트' && <AgentSettings />}
        {tab === '도구' && <ToolSettings />}
        {tab === '성능' && <><div className="card"><InterpretationParallelPanel /></div><div className="card"><PeopleSettingsPanel /></div><div className="card"><GpuSettings /></div></>}
        {tab === '검색 품질' && <div className="card"><SearchQuality /></div>}
        {tab === '데이터 관리' && <><RebuildSettings /><div className="card reset-zone"><ResetPanel /></div></>}
      </div>
    </div>
  </FoldedHints>
}

function RebuildSettings() {
  const [confirmed, setConfirmed] = useState(false)
  const [model, setModel] = useState('')
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const rebuild = async () => {
    setPending(true)
    try { const result = await request<{ id: number }>('/index/rebuild', { confirmed, model }); setMessage(`검색 색인 다시 만들기 #${result.id}를 시작했습니다. 진행은 가져오기 탭에서 볼 수 있습니다.`); setConfirmed(false) }
    catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  return <section className="card setup-form"><h3>검색 색인 처음부터 다시 만들기</h3><p className="hint">모든 검색 색인을 지우고 새 모델로 다시 만듭니다. 시간이 오래 걸리며 그동안 의미 검색이 중지됩니다. 메일 원문·정규화·AI 요약·위키·사용자 입력은 유지합니다.</p><ModelPicker forRebuild onReady={setModel} /><label><input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />경고를 읽었으며 검색 색인을 처음부터 다시 만드는 데 동의합니다.</label><div className="actions"><button disabled={!confirmed || !model || pending} onClick={() => void rebuild()}>검색 색인 처음부터 다시 만들기</button></div>{message && <p role="status">{message}</p>}</section>
}

function GpuSettings() {
  const { data, error, refresh } = useRemote<{ items: { model: string; required_gb: number | null }[] }>('/settings/gpu')
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const save = async (model: string, value: string) => {
    setPending(true); setMessage('')
    try { await request('/settings/gpu', { model, required_gb: Number(value) }); await refresh(); setMessage('필요 GPU 메모리를 저장했습니다.') }
    catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }
  return <section className="setup-form"><Titled title="모델별 GPU 메모리"><p className="muted">모델 필요량에 여유 1 GB를 더해 확인합니다. 부족하면 1분마다 확인하고 1시간 수집은 10분, 나머지 빌드는 30분 뒤 일시정지합니다.</p></Titled>
    {data?.items.map((item) => { const value = drafts[item.model] ?? (item.required_gb == null ? '' : String(Math.round(item.required_gb * 10) / 10)); return <div key={item.model}><label>{item.model} · 필요 GB<input aria-label={`${item.model} 필요 GB`} type="number" min="0" max="128" step="0.1" value={value} onChange={(e) => setDrafts({ ...drafts, [item.model]: e.target.value })} /></label><button disabled={pending || value === '' || !Number.isFinite(Number(value)) || Number(value) < 0 || Number(value) > 128} onClick={() => void save(item.model, value)}>저장</button></div> })}
    {(message || error) && <p role="status">{message || error}</p>}
  </section>
}
