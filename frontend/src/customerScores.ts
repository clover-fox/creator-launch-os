import { format } from 'echarts/core'

export type ScorePoint = {
  date: string
  visits: number
  raw: number
  weight: number
  score: number
  changes: string[]
  simulated?: boolean
}

export type CustomerScores = {
  customer_id: string
  customer_name: string
  points: ScorePoint[]  // 接口按拜访日升序返回，同一天合并成一个点
}

type AnalysisDay = { round: number; date: string }
const colors = ['#1f6feb', '#2f9e44', '#d9480f', '#0b7285', '#9c6b00', '#7048e8', '#c2255c', '#5c940d', '#868e96']
const axisText = { color: '#687787' }

function datum(customer: CustomerScores, pt: ScorePoint) {
  return {
    symbol: pt.simulated ? 'diamond' : undefined,
    value: [pt.date, pt.score], pt, customer_id: customer.customer_id, customer_name: customer.customer_name,
  }
}

const tooltip = {
  trigger: 'item', confine: true,
  formatter: ({ data }: { data: ReturnType<typeof datum> }) => {
    const pt = data?.pt
    if (!pt) return ''
    const name = format.encodeHTML(`${data.customer_id} ${data.customer_name}`)
    const visits = pt.visits > 1 ? `（当天 ${pt.visits} 次拜访）` : ''
    const changes = pt.changes.join('，')
    const detail = changes === '第一次记录' ? '首次拜访' : `较上次拜访　${format.encodeHTML(changes)}`
    return `${name}<br/>${pt.date}${visits}　得分 <b>${pt.score}</b><br/>原始分 ${pt.raw} × 权重 ${pt.weight}<br/>${detail}${pt.simulated ? '<br/>含模拟反馈' : ''}`
  },
}

// 横轴是实际拜访日期，只连接同一客户的数据点。
export function trendOption(lines: CustomerScores[], rounds: AnalysisDay[]) {
  const days = [...lines.flatMap(l => l.points.map(p => p.date)), ...rounds.map(d => d.date)].sort()
  const pad = (d: string, n: number) => new Date(d + 'T00:00:00').getTime() + n * 86400000
  const marks = rounds.map(d => ({ xAxis: d.date, label: { formatter: `第${d.round}轮`, position: 'insideEndTop', color: '#606266' } }))
  const names = lines.map(l => `${l.customer_id} ${l.customer_name}`)
  return {
    tooltip,
    legend: { type: 'scroll', bottom: 0, data: names },
    grid: { left: 44, right: 40, top: 35, bottom: 56 },
    xAxis: {
      type: 'time', axisLine: { onZero: false },
      min: days.length ? pad(days[0], -3) : undefined, max: days.length ? pad(days[days.length - 1], 3) : undefined,
      axisLabel: { ...axisText, formatter: '{MM}-{dd}' },
    },
    yAxis: { type: 'value', name: '得分', axisLabel: axisText, minInterval: 1 },
    series: [
      ...lines.map((l, i) => ({
        name: names[i], type: 'line', color: colors[i % colors.length],
        symbol: 'circle', symbolSize: 8, showSymbol: true, emphasis: { focus: 'series' },
        data: l.points.map(pt => datum(l, pt)),
        endLabel: {
          show: true, formatter: () => l.customer_id, color: 'inherit',
          backgroundColor: '#fff', padding: [1, 2],
        },
        labelLayout: { hideOverlap: true, moveOverlap: 'shiftY' },
      })),
      // 轮次线独立于客户图例，隐藏客户时仍保留。
      { name: '分析日期', type: 'line', data: [], silent: true,
        markLine: { symbol: 'none', silent: true, lineStyle: { type: 'dashed', color: '#909399' }, data: marks } },
    ],
  }
}
