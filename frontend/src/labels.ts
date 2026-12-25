import MarkdownIt from 'markdown-it'

export const md = new MarkdownIt({ html: false, linkify: true, breaks: true })

export const LEVELS = [
  { value: 'VERIFIED', label: '已核实', type: 'success' },
  { value: 'COMMITTED', label: '已约定', type: 'primary' },
  { value: 'INTENT', label: '仅意向', type: 'warning' },
  { value: 'PENDING', label: '待核', type: 'info' },
] as const

export const LEVEL_LABEL: Record<string, string> = {
  VERIFIED: '已核实',
  COMMITTED: '已约定',
  INTENT: '仅意向',
  PENDING: '待核',
  NONE: '无',
}
export const LEVEL_TYPE: Record<string, any> = {
  VERIFIED: 'success',
  COMMITTED: 'primary',
  INTENT: 'warning',
  PENDING: 'info',
  NONE: 'info',
}

export const CLAIM_TYPES = [
  { value: 'ENGAGEMENT', label: '推进' },
  { value: 'PURCHASE', label: '采购' },
  { value: 'NEED', label: '需求' },
  { value: 'RISK', label: '风险' },
]
export const CLAIM_LABEL: Record<string, string> = Object.fromEntries(CLAIM_TYPES.map((c) => [c.value, c.label]))

export const CATEGORY_LABEL: Record<string, string> = { EVENT: '客户活动', DEEP: '深度评估/培训' }
export const categoryLabel = (c: string) => CATEGORY_LABEL[c] ?? c
export const RES_LABEL: Record<string, string> = { budget_wan: '万', person_days_cap: '人天', event_cap: '场', deep_cap: '深度', remote_hours: '小时' }
export function fmtUsage(c: Record<string, number>, names?: Record<string, string>): string {
  return Object.entries(c || {})
    .map(([k, v]) => `${Number.isInteger(v) ? v : Number(v).toFixed(1)}${names?.[k] ?? RES_LABEL[k] ?? '（其他资源）'}`)
    .join(' / ')
}
export const PERIOD_LABEL: Record<string, string> = { FIRST: '首轮30天', LATER: '后续60天' }
export const SOURCE_TYPES = ['访谈记录', '会议纪要', '电话纪要', '门店回复', '邮件', '销售周报', '电话', '其他']
export const STATUS_LABEL: Record<string, string> = { DRAFT: 'AI草稿', CONFIRMED: '已确认', REJECTED: '已驳回' }
export const TASK_STATUS = [
  { value: 'TODO', label: '待办' },
  { value: 'DOING', label: '进行中' },
  { value: 'DONE', label: '已完成' },
  { value: 'CANCELLED', label: '已取消' },
]
export function touchLabel(state: string): string {
  return state === 'answered' ? '已答复' : state === 'no_answer' ? '已问未答' : '没去问'
}

export function capColor(used: number, cap: number | null): string {
  if (cap === null || cap === undefined) return '#909399'
  if (used > cap + 1e-9) return '#f56c6c'
  if (cap - used < 1e-9) return '#e6a23c'
  return '#409eff'
}
export function pct(used: number, cap: number | null): number {
  if (!cap) return 0
  return Math.min(100, Math.round((used / cap) * 100))
}

/** 八个维度，说法与 docs/系统说明.md 第三节一致 */
export const DIMS = [
  { code: 'N', name: '需求匹配', question: '有没有落在产品用途内的具体场景？' },
  { code: 'K', name: '关键人角色', question: '有没有确认负责这个动作的人？' },
  { code: 'M', name: '下一步承诺', question: '对这个动作，客户愿意、已约定日期，还是已完成？（按承诺事项分别记，格子里显示最高的那一级）' },
  { code: 'P', name: '决策路径', question: '该找谁、流程怎么走？' },
  { code: 'A', name: '组织授权', question: '有权方允许做什么？' },
  { code: 'B', name: '预算采购', question: '本周期有没有预算、立项？' },
  { code: 'D', name: '落地条件', question: '培训的人选、场地、时长落实了没有？' },
  { code: 'C', name: '竞争与限制', question: '竞品和排他、档期、准入限制（只有 -3 阻断对应动作）' },
] as const

/** 维度取值 0 的统一说法：未知不等于否定 */
export const UNKNOWN_TEXT = '还不确定'
export const UNKNOWN_HINT = '还不确定：过不了需要这一级的过关条件，但不会因此放弃这家客户，系统会派人先去问清楚。'

/** 主行动（规则里的七种判定）对应的日常说法和颜色。规则原文 label 照样展示，这里只换一个评委看得懂的标题。
 *  short 是图例和节点图里的简称；color 七种各不相同，表格标签和节点图小标签共用。 */
export const ACTION_PLAIN: Record<string, { text: string; short: string; color: string }> = {
  加码: { text: '推进', short: '推进', color: '#2f9e44' },
  核实: { text: '先去问清楚', short: '先去问清楚', color: '#1f6feb' },
  转向: { text: '转向：换一条路走', short: '转向', color: '#d9480f' },
  暂停: { text: '暂停，到期再去问', short: '暂停', color: '#9c6b00' },
  维持: { text: '保持联系，暂不投资源', short: '保持联系', color: '#0b7285' },
  归档: { text: '放弃（归档）', short: '放弃', color: '#868e96' },
  合规阻断: { text: '合规不允许，全部停下', short: '合规阻断', color: '#c92a2a' },
}
/** 主行动标签的颜色：文字和边框用主色，底色用浅色。 */
export function actionTagStyle(kind: string): Record<string, string> {
  const c = ACTION_PLAIN[kind]?.color ?? '#909399'
  return { '--el-tag-text-color': c, '--el-tag-border-color': c + '66', '--el-tag-bg-color': c + '12' }
}

/** 把规则原文的主行动换成一句人话，例如「加码：可排 R2」→「推进：R2 旗舰卖场试销辅导已过关，可以在「方案分析」里排」 */
export function actionPlain(kind: string, label: string, actName: (id: string) => string): string {
  const base = ACTION_PLAIN[kind]?.text ?? kind
  const m = label.match(/^加码：(可排可执行|可排) (R\d+)(.*)$/)
  if (m) {
    const tail = m[3] ? m[3].replace(/^（|）$/g, '') : ''
    const main = m[1] === '可排可执行' ? `推进：${actName(m[2])} 条件已够，排进方案就可以做` : `推进：${actName(m[2])} 已过关，可以在「方案分析」里排`
    return tail ? `${main}（${tail}）` : main
  }
  const r = label.match(/^核实：可排 (R\d+)，(.+)后执行$/)
  if (r) return `先去问清楚：${actName(r[1])} 已过关可排，${r[2]}后再做`
  const rest = label.includes('：') ? label.slice(label.indexOf('：') + 1) : ''
  if (kind === '核实') return rest ? `先去问清楚，方式：${rest}` : base
  if (kind === '维持') return rest ? `${base}（方式：${rest}）` : label.includes('触达日志') ? `${base}（有没有回应只按联系记录计数）` : base
  if (kind === '暂停') {
    const r = label.match(/按规则 (\d{4}-\d{2}-\d{2}) 再问/)
    if (r) return `暂停，按规则 ${r[1]} 再问（原文没写日期）`
    const d = label.match(/(\d{4}-\d{2}-\d{2}) 自动重开核实/)
    return d ? `暂停，到 ${d[1]} 自动重新去问` : `暂停：${label.replace(/^暂停，?/, '')}`
  }
  if (kind === '归档' || kind === '转向') return rest ? `${base.split('：')[0]}：${rest}` : base
  return base
}
