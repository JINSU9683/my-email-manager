import { Component, type ErrorInfo, type ReactNode } from 'react'

// 화면을 그리다 오류가 나면 빈 화면 대신 복구 안내를 보인다(가져오기 초기화 설계 3절 "재점검 뒤 고침").
export class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null }

  static getDerivedStateFromError(error: Error) {
    return { error }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('화면 오류', error, info.componentStack)
  }

  render() {
    if (!this.state.error) return this.props.children
    return <section className="card" role="alert">
      <h3>화면을 그리지 못했습니다</h3>
      <p>서버를 다시 켰거나 데이터 폴더가 바뀌었다면 다시 읽으면 대개 해결됩니다.</p>
      <p className="muted">{this.state.error.message}</p>
      <div className="actions">
        <button type="button" onClick={() => window.location.reload()}>다시 읽기</button>
        <button type="button" onClick={() => window.location.assign(window.location.pathname)}>처음 화면으로</button>
      </div>
    </section>
  }
}
