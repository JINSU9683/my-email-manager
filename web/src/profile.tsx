import { useEffect, useState } from 'react'
import { request } from './http.ts'
import { Titled } from './info.tsx'

type Profile = { names: string[]; addresses: string[]; work: string; detected_names: string[]; detected_addresses: string[] }
const errorText = (e: unknown) => e instanceof Error ? e.message : String(e)

export function ProfileCard() {
  const [profile, setProfile] = useState<Profile | null>(null)
  const [saved, setSaved] = useState<Profile | null>(null)
  const [name, setName] = useState('')
  const [address, setAddress] = useState('')
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  useEffect(() => {
    let cancelled = false
    void request<Profile>('/settings/profile').then(value => { if (!cancelled) { setProfile(value); setSaved(value) } }).catch(e => { if (!cancelled) setMessage(errorText(e)) })
    return () => { cancelled = true }
  }, [])
  const add = (field: 'names' | 'addresses', value: string) => {
    if (!profile || !value.trim()) return
    setProfile({ ...profile, [field]: [...profile[field], value.trim()] }); setMessage('')
    if (field === 'names') setName(''); else setAddress('')
  }
  const remove = (field: 'names' | 'addresses', index: number) => {
    if (profile) setProfile({ ...profile, [field]: profile[field].filter((_, i) => i !== index) })
    setMessage('')
  }
  const dirty = profile !== saved || !!name.trim() || !!address.trim()
  const revert = () => {
    setProfile(saved)
    setName(''); setAddress(''); setMessage('')
  }
  const save = async () => {
    if (!profile) return
    setPending(true); setMessage('')
    // 추가 버튼을 누르지 않은 입력도 함께 저장한다.
    const names = name.trim() ? [...profile.names, name.trim()] : profile.names
    const addresses = address.trim() ? [...profile.addresses, address.trim()] : profile.addresses
    try {
      const result = await request<Profile>('/settings/profile', { names, addresses, work: profile.work }, undefined, 'PUT')
      setProfile(result); setSaved(result)
      setName(''); setAddress(''); setMessage('프로필을 저장했습니다.')
    } catch (e) { setMessage(errorText(e)) } finally { setPending(false) }
  }
  return <section className="card setup-form profile-card" aria-label="사용자 프로필"><Titled as="h2" title="사용자 프로필">
    <p>이름과 이메일 주소를 자동 감지한 값과 합쳐 내 주소와 나를 부르는 이름으로 씁니다. 입력하지 않으면 자동 감지한 값만 씁니다.</p>
    <p className="muted">이미 끝난 등재 판정은 자동으로 바뀌지 않습니다. 필요한 경우 등재 규칙에서 “지금 기존 메일에 적용”을 실행하세요.</p></Titled>
    {profile && <>
    <div role="group" aria-label="자동 감지한 값"><Titled title="자동 감지한 값 · 읽기 전용">
      <p className="muted">보낸 편지함 사본에서 감지했습니다.</p></Titled>
      <p>이름: {profile.detected_names.length ? profile.detected_names.map(value => <span className="profile-detected" key={value}>{value}</span>) : '없음'}</p>
      <p>주소: {profile.detected_addresses.length ? profile.detected_addresses.map(value => <span className="profile-detected" key={value}>{value}</span>) : '없음'}</p>
    </div>
    <fieldset disabled={pending}><legend>직접 입력한 값</legend>
      <Titled title="사용자 이름"><p className="muted">성명, 영문 이름, 호칭 등 최대 10개, 각 100자</p></Titled>
      <ul className="profile-values">{profile.names.map((value, index) => <li key={index}><span>{value}</span><button aria-label={`${value} 이름 삭제`} onClick={() => remove('names', index)}>삭제</button></li>)}</ul>
      <label><input aria-label="추가할 사용자 이름" placeholder="예: 홍길동" value={name} onChange={e => { setName(e.target.value); setMessage('') }} /></label>
      <div className="actions"><button disabled={!name.trim()} onClick={() => add('names', name)}>이름 추가</button></div>
      <Titled title="이메일 주소"><p className="muted">별칭 주소 포함 최대 20개, 각 254자. 대소문자는 구분하지 않습니다.</p></Titled>
      <ul className="profile-values">{profile.addresses.map((value, index) => <li key={index}><span>{value}</span><button aria-label={`${value} 주소 삭제`} onClick={() => remove('addresses', index)}>삭제</button></li>)}</ul>
      <label><input aria-label="추가할 이메일 주소" placeholder="name@example.com" type="text" inputMode="email" value={address} onChange={e => { setAddress(e.target.value); setMessage('') }} /></label>
      <div className="actions"><button disabled={!address.trim()} onClick={() => add('addresses', address)}>주소 추가</button></div>
      <Titled title="주요 업무"><p className="muted">맡은 일을 한 문장으로, 최대 200자. 질문 탭 에이전트가 “내 일”, “우리 팀” 같은 질문의 기준으로 씁니다.</p></Titled>
      <label><input aria-label="주요 업무" placeholder="예: 제품 개발 일정과 협력사 관리" value={profile.work} maxLength={200} onChange={e => { setProfile({ ...profile, work: e.target.value }); setMessage('') }} /></label>
      <div className="actions">
        <button className="settings-primary" disabled={!dirty} onClick={() => void save()}>{pending ? '저장 중…' : '프로필 저장'}</button>
        {dirty && <button onClick={revert}>변경 취소</button>}
      </div>
      {dirty && !pending && !message && <p className="muted" role="status">저장하지 않은 변경 사항이 있습니다. 입력 중인 이름과 주소도 함께 저장됩니다.</p>}
    </fieldset>
    </>}
    {message && <p role="status">{message}</p>}
  </section>
}
