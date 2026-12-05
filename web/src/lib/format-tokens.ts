export function formatCompactTokens(value: number): string {
  if (value < 1000) return String(value)
  const tenths = Math.round(value / 100)
  return `${Math.floor(tenths / 10)}k.${tenths % 10}`
}
