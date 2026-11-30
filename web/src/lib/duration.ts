// 예상 시간 표시: 1분 미만, 약 N분, 약 N시간 M분.
export function duration(seconds: number) {
  if (seconds < 60) return '1분 미만'
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `약 ${minutes}분`
  const hours = Math.floor(minutes / 60), rest = minutes % 60
  return `약 ${hours}시간${rest ? ` ${rest}분` : ''}`
}
