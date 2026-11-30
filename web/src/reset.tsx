import { useCallback, useEffect, useState } from 'react'
import { request } from './http.ts'

// 가져오기 초기화(가져오기 초기화 설계 "흐름 1·5"): 파서를 고친 뒤 가져온 메일을 처음부터 다시 읽는다.
type ResetStatus = {
  pending: boolean; restartable: boolean; data_dir: string; data_bytes: number; mails: number
  backups: { name: string; bytes: number }[]; last: { backup: string; unlinkable: number } | null; blocked: string | null
}

const gb = (bytes: number) => `${(bytes / 1024 ** 3).toFixed(2)} GB`
const wait = (ms: number) => new Promise(resolve => window.setTimeout(resolve, ms))

export function ResetPanel() {
  const [status, setStatus] = useState<ResetStatus | null>(null)
  const [error, setError] = useState('')
  const [confirmed, setConfirmed] = useState(false)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  const [deleting, setDeleting] = useState<string | null>(null)
  const refresh = useCallback(async () => {
    try { setStatus(await request<ResetStatus>('/reset', undefined, undefined, 'GET')); setError('') }
    catch (e) { setError(String(e)) }
  }, [])
  useEffect(() => {
    let cancelled = false
    void request<ResetStatus>('/reset', undefined, undefined, 'GET')
      .then((value) => { if (!cancelled) setStatus(value) })
      .catch((e: unknown) => { if (!cancelled) setError(String(e)) })
    return () => { cancelled = true }
  }, [])

  const reset = async () => {
    setPending(true); setMessage('')
    try {
      const result = await request<{ restarting: boolean }>('/reset/import', { confirmed: true })
      setConfirmed(false)
      if (!result.restarting) {
        setMessage('초기화를 예약했습니다. 서버 창을 닫고 serve.cmd로 다시 켜면 초기화한 뒤 처음 가져오기를 시작합니다.')
        await refresh()
        return
      }
      setMessage('서버를 다시 켜는 중… 옛 데이터를 옮기고 새로 시작합니다. 창을 닫지 마세요.')
      // 서버가 끝났다가 다시 뜰 때까지 기다린다. 다시 뜨면 화면을 새로 읽어 가져오기 진행을 보인다.
      await wait(2000)
      for (;;) {
        try { await request('/health', undefined, undefined, 'GET'); break }
        catch { await wait(1000) }
      }
      window.location.reload()
    } catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }

  const remove = async (name: string) => {
    setPending(true); setMessage('')
    try { await request('/reset/backups/delete', { name }); setDeleting(null); await refresh() }
    catch (e) { setMessage(String(e)) }
    finally { setPending(false) }
  }

  const backupName = `${status?.data_dir.split(/[\\/]/).pop() ?? 'MailManager'}.before-reset-날짜`
  return <section className="setup-form" aria-labelledby="reset-title"><h3 id="reset-title">가져온 메일 초기화</h3>
    <p>파서를 고친 뒤처럼 가져온 메일을 처음부터 다시 읽을 때 씁니다. 서버를 다시 켜면서 새 데이터로 바꾸고 처음 가져오기를 바로 시작합니다.</p>
    <ul>
      <li><strong>지울 것</strong>: 가져온 메일, 첨부, 검색 색인, AI 정리 결과</li>
      <li><strong>남길 것</strong>: 설정, LLM 연결, 임베딩 모델, 가져올 곳, 규칙 · 직접 고친 결정·답한 판단 요청·즐겨찾기 카드·질문 대화(같은 메일을 다시 가져오면 다시 이어집니다)</li>
    </ul>
    {status && <p className="muted">지금 메일 {status.mails.toLocaleString('ko-KR')}통 · 데이터 {gb(status.data_bytes)} · 옛 데이터는 지우지 않고 <code>{backupName}</code> 폴더로 남깁니다.</p>}
    {status?.blocked && <p className="error" role="alert">{status.blocked}</p>}
    {status?.pending && !status.blocked && <p role="status">초기화를 기다리는 중입니다. 서버를 다시 켜면 진행합니다.</p>}
    {status?.last && <p role="status">초기화 완료 · 옛 데이터 <code>{status.last.backup}</code>{status.last.unlinkable > 0 && ` · 메일 고유 번호가 없어 다시 잇지 못하는 입력 ${status.last.unlinkable}개`}</p>}
    <label><input type="checkbox" checked={confirmed} disabled={pending || !!status?.pending} onChange={(e) => setConfirmed(e.target.checked)} />옛 데이터는 따로 남고, 가져오기를 처음부터 다시 하는 데 동의합니다.</label>
    <div className="actions"><button disabled={!confirmed || pending || !status || status.pending} onClick={() => void reset()}>가져온 메일 초기화</button></div>
    {!!status?.backups.length && <><h4>초기화 전 데이터</h4><ul>{status.backups.map((item) => <li key={item.name}><code>{item.name}</code> · {gb(item.bytes)} {deleting === item.name
      ? <><span>영구히 지울까요?</span> <button disabled={pending} onClick={() => void remove(item.name)}>지우기 확정</button><button disabled={pending} onClick={() => setDeleting(null)}>돌아가기</button></>
      : <button disabled={pending} onClick={() => setDeleting(item.name)}>지우기</button>}</li>)}</ul></>}
    {(message || error) && <p role="status">{message || error}</p>}
  </section>
}
