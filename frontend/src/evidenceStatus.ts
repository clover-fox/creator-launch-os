export function evidenceStatus(row: {
  status: string
  value: number
  fact_date?: string | null
  valid_until?: string | null
}, day?: string): string {
  if (row.status === 'WITHDRAWN') return '已撤回'
  if (row.status === 'SUPERSEDED') return '已取代'
  if (day && row.valid_until && row.valid_until < day) return '已过期'
  if (day && row.fact_date && row.fact_date > day) return '未到生效日'
  return row.value === 0 ? '证据不足' : '算数'
}
