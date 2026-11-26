// 빌드를 시작·종료한 화면이 부른다. 위쪽 상태 표시가 다음 5초 주기를 기다리지 않고 바로 다시 읽는다.
export const HEALTH_REFRESH_EVENT = 'mailmgr:health-refresh'
export function refreshHealth() { window.dispatchEvent(new Event(HEALTH_REFRESH_EVENT)) }
