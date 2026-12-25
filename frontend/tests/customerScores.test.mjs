// 运行：node --experimental-strip-types --test tests/customerScores.test.mjs
import assert from 'node:assert/strict'
import test from 'node:test'
import { trendOption } from '../src/customerScores.ts'

const point = (date, score, extra = {}) => ({
  date, visits: 1, score, raw: score, weight: 1, changes: ['第一次记录'], ...extra,
})
const records = [
  { customer_id: 'C01', customer_name: '同名医院', points: [point('2026-11-04', 0)] },
  { customer_id: 'C02', customer_name: '同名医院', points: [point('2026-11-06', -1)] },
]

test('同名客户各自一条真实拜访趋势，单点和负分保留', () => {
  const chart = trendOption(records, [])

  assert.equal(chart.xAxis.type, 'time')
  assert.deepEqual(chart.legend.data, ['C01 同名医院', 'C02 同名医院'])
  assert.deepEqual(chart.series.slice(0, 2).map(s => s.data.map(p => p.value)), [
    [['2026-11-04', 0]],
    [['2026-11-06', -1]],
  ])
  assert.equal(chart.series[0].endLabel.show, true)
  assert.equal(chart.series[0].endLabel.formatter(), 'C01')
  assert.deepEqual(chart.series[0].labelLayout, { hideOverlap: true, moveOverlap: 'shiftY' })
  assert.equal(chart.series[0].data[0].symbol, undefined)
})

test('多次拜访只按接口提供的实际日期取点，并保留轮次参考线和加权解释', () => {
  const mixed = [{
    ...records[0],
    points: [
      records[0].points[0],
      point('2026-11-23', 2.5, { raw: 2, weight: 1.25, visits: 2, changes: ['需求 0→2'] }),
    ],
  }, records[1]]
  const chart = trendOption(mixed, [{ round: 1, date: '2026-11-18' }])

  assert.deepEqual(chart.series[0].data.map(p => p.value), [
    ['2026-11-04', 0], ['2026-11-23', 2.5],
  ])
  assert.deepEqual(chart.series[1].data.map(p => p.value), [['2026-11-06', -1]])
  assert.equal(chart.series[2].markLine.data[0].xAxis, '2026-11-18')
  const tooltip = chart.tooltip.formatter({ data: chart.series[0].data[1] })
  assert.match(tooltip, /C01 同名医院.*2026-11-23.*当天 2 次拜访.*原始分 2 × 权重 1.25/)
  assert.doesNotMatch(tooltip, /模拟|diamond/)
})

test('没有拜访点时不造点，仍能生成空趋势和参考线序列', () => {
  const chart = trendOption([], [{ round: 1, date: '2026-11-18' }])

  assert.deepEqual(chart.legend.data, [])
  assert.equal(chart.series.length, 1)
  assert.deepEqual(chart.series[0].data, [])
  assert.equal(chart.series[0].markLine.data[0].xAxis, '2026-11-18')
})

test('模拟反馈保留菱形标记和提示', () => {
  const chart = trendOption([{ ...records[0], points: [point('2026-11-25', 2, { simulated: true })] }], [])
  const data = chart.series[0].data[0]
  assert.equal(data.symbol, 'diamond')
  assert.match(chart.tooltip.formatter({ data }), /模拟反馈/)
})
