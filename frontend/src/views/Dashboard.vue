<template>
  <div class="page">
    <div class="toolbar">
      <h2 class="page-title">增长驾驶舱 <HelpTip label="驾驶舱">
        查看已排方案、各轮执行结果、达人热度变化和下一步行动。
        <router-link to="/roadshow">路演</router-link> · <router-link to="/analysis">方案分析</router-link>
      </HelpTip></h2>
      <span class="spacer" />
      <span class="muted" v-if="data?.latest_visit">拜访记录截至 {{ data.latest_visit }}</span>
    </div>

    <section class="sales-hero">
      <div><span class="sales-eyebrow">NOVA / HALO GLASS · CREATOR LAUNCH OS</span><h1>让每一条内容，<br>都投向更高的声量。</h1><p>把预算、样机和沟通人天变成可执行的达人组合。<br>从内容证据出发，看清每一次投放背后的取舍。</p><router-link to="/analysis" class="hero-cta">开始组合推演 <span>↗</span></router-link><router-link to="/roadshow" class="hero-secondary">看懂求解方法 →</router-link></div>
      <div class="hero-product" aria-hidden="true"><div class="product-orbit"></div><div class="charging-case"><span>NOVA</span><i></i></div><div class="earbud left"></div><div class="earbud right"></div><div class="product-caption">Halo Glass<small>MAKE THE FUTURE VISIBLE.</small></div></div>
    </section>
    <div class="sales-metrics"><div><small>模拟达人池</small><b>{{ store.customers.length }}<em> 位</em></b><span>科技测评 / 生活方式 / 摄影创作者</span></div><div><small>可配置内容动作</small><b>{{ store.actions.length }}<em> 种</em></b><span>寄样、共创、直播与线下体验</span></div><div><small>已生成投放组合</small><b>{{ data?.rounds?.length ?? 0 }}<em> 轮</em></b><span>每轮保留输入与结果，支持复盘核对</span></div><div><small>数据环境</small><b class="simulation-label">全模拟</b><span>不代表真实达人报价或转化预测</span></div></div>
    <template v-if="data">
      <!-- 1 各轮方案 -->
      <el-card class="block">
        <template #header>
          <div class="toolbar" style="margin: 0">
            <span class="card-title">各轮方案 <HelpTip label="方案执行">
              <div>方案生效后，动作下发到<router-link :to="{ path: '/tasks', query: { on: data.next.work_items.day } }">行动清单</router-link>。业务员在行动上反馈（记一次拜访），这一轮就有了执行结果。</div>
              <div>执行结果按以下规则判定</div>
              <ul><li v-for="t in data.outcome_rules" :key="t">{{ t }}</li></ul>
            </HelpTip></span>
          </div>
        </template>
        <div v-if="!data.rounds.length" class="muted">还没有生效方案。<router-link to="/analysis">算第一轮</router-link></div>
        <div v-else class="grid-2">
          <el-table :data="data.rounds" size="small" border row-key="id">
            <el-table-column type="expand">
              <template #default="{ row }">
                <div class="items">
                  <div v-for="it in row.items" :key="it.action_id + it.customer_id" class="item-line">
                    <el-tag size="small" effect="plain">{{ it.action_id }}</el-tag>
                    <router-link :to="{ path: '/evidence', query: { customer: it.customer_id } }">{{ it.customer_name }} <span class="muted">{{ it.customer_id }}</span></router-link>
                                          <el-tag size="small" :color="outcomeColor(it.outcome)" effect="dark" style="border: none">{{ it.outcome_text }}</el-tag>
                    <HelpTip v-if="it.basis.length" label="执行结果依据">{{ it.basis.join('。') }}</HelpTip>
                    <span class="muted" v-if="it.visit_dates.length">反馈 {{ it.visit_dates.join('、') }}<template v-if="it.visits > it.visit_dates.length">（共 {{ it.visits }} 条）</template></span>
                    <el-tag v-if="it.late" size="small" type="warning" effect="plain">迟报</el-tag>
                    <span v-for="q in it.quotes" :key="q.visit_id" class="quote-inline">“{{ q.text }}”</span>
                    <el-tag v-if="it.simulated" size="small" type="info">模拟反馈</el-tag>
                  </div>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="轮次" width="58" align="center"><template #default="{ row }">第 {{ row.round }} 轮</template></el-table-column>
            <el-table-column label="分析日期" width="98">
              <template #default="{ row }"><router-link :to="{ path: '/analysis', query: { id: row.id } }">{{ row.as_of }}</router-link></template>
            </el-table-column>
            <el-table-column prop="goal_label" label="本轮目标" width="84" />
            <el-table-column prop="actions" label="动作" width="54" align="center" />
            <el-table-column label="投入" min-width="150">
              <template #default="{ row }">{{ fmtNum(row.usage.budget_wan) }} 万 · {{ fmtNum(row.usage.person_days) }} 人天 · {{ row.usage.event_cap }} 场 · {{ row.usage.deep_cap }} 次深度</template>
            </el-table-column>
            <el-table-column label="执行" width="90" align="center">
              <template #default="{ row }"><el-tag size="small" :type="statusType(row.status)">{{ row.status }}</el-tag></template>
            </el-table-column>
          </el-table>
          <div>
            <div class="chart-title">各轮预算投入（万元，按客群分色）</div>
            <EChart :option="spendOption" height="220px" />
          </div>
        </div>
      </el-card>

      <!-- 3 执行结果统计 + 4 得分变化 -->
      <div class="grid-2 block">
        <el-card>
          <template #header><span class="card-title">执行结果统计</span></template>
          <div v-if="!executedTotal" class="muted">还没有执行结果。</div>
          <div v-else class="grid-2 tight">
            <div><div class="chart-title">全部轮次合计</div><EChart :option="donutOption" height="220px" /></div>
            <div><div class="chart-title">每轮的四类结果</div><EChart :option="roundOutcomeOption" height="220px" /></div>
          </div>
        </el-card>
        <el-card>
          <template #header><span class="card-title">执行后得分变化最大的客户 <HelpTip label="得分变化">
            从第一次排上动作的分析日期算到最后一次执行拜访。得分等于原始分乘客群权重。点条形可查看客户证据。
          </HelpTip></span></template>
          <div v-if="!changeRows.length" class="muted">还没有抽取完成的执行反馈，暂时无法比较得分。</div>
          <template v-else>
            <EChart :option="changeOption" :height="`${Math.max(140, changeRows.length * 30 + 40)}px`" @click="goCustomer" />
          </template>
        </el-card>
      </div>

      <!-- 5 下一步 + 6 阶段分布 -->
      <div class="grid-2 block">
        <el-card>
          <template #header><span class="card-title">下一步</span> <span class="muted small">行动截至 {{ data.next.work_items.day }}</span></template>
          <div class="next-line">
            <span class="kpi-val">{{ data.next.work_items.open }}</span><span>件行动还没反馈</span>
            <span class="muted small">（方案动作 {{ data.next.work_items.plan_open }} 件、核实任务 {{ data.next.pending_questions }} 件<template v-if="data.next.work_items.overdue">，其中 {{ data.next.work_items.overdue }} 件已逾期</template>）</span>
            <router-link :to="{ path: '/tasks', query: { on: data.next.work_items.day } }">去「行动清单」反馈 →</router-link>
          </div>
          <template v-if="data.next.review">
            <div class="next-line">
              <strong>{{ data.next.review.status === 'effective' ? '最新生效方案的复盘判定' : '诊断记录复盘（暂无生效方案）' }}</strong>
              <router-link :to="{ path: '/analysis', query: { id: data.next.review.analysis_id } }" class="small">第 {{ data.next.review.analysis_id }} 次 · {{ data.next.review.as_of }}</router-link>
              <span class="muted small" v-if="!data.next.review.is_review">（还没到复盘日 {{ data.next.review.review_day }}，只是试看，不暂停客群）</span>
            </div>
            <div class="verdicts">
              <span v-for="v in data.next.review.verdicts" :key="v.segment_id">{{ v.name }}
                <el-tag size="small" :type="v.verdict === '暂停' ? 'warning' : v.verdict === '维持' ? 'info' : 'success'">{{ v.verdict }}</el-tag></span>
            </div>
          </template>
          <div v-for="p in data.next.paused" :key="p.segment_id" class="paused">
            <el-tag size="small" type="warning">已暂停</el-tag> {{ p.name }}：<span class="muted">{{ p.basis }}</span>
          </div>
          <div class="next-line" v-if="data.next.review && !data.next.paused.length"><span class="muted small">没有客群被这次复盘判暂停。</span></div>
          <div class="next-line" v-if="!data.next.review"><span class="muted small">还没有分析记录，暂无复盘判定。</span></div>
          <el-alert v-if="advice" :closable="false" type="info" class="advice">
            <template #title>
              <span>{{ advice.text }}</span>
              <el-tag size="small" effect="plain" style="margin-left: 8px">{{ advice.source === 'ai' ? 'AI 建议，数字已核对' : '规则建议' }}</el-tag>
              <HelpTip v-if="advice.checks?.length" label="建议核对记录">{{ advice.checks.join('。') }}</HelpTip>
            </template>
          </el-alert>
          <div v-else class="muted small advice">正在生成建议…</div>
        </el-card>
        <el-card>
          <template #header><span class="card-title">客户走到哪一步（按截至 {{ data.latest_visit }} 的拜访）</span></template>
          <EChart :option="stageOption" height="230px" />
        </el-card>
      </div>

      <!-- 7 各客群客户得分折线 -->
      <el-card id="customer-scores" class="block">
        <template #header>
          <div class="toolbar" style="margin: 0">
            <span class="card-title">各客群客户得分变化 <HelpTip label="客户得分">
              {{ data.weights_note }} 同一天多次拜访取当天最终得分。菱形点含模拟反馈。竖虚线表示各轮分析日期。点击图例可显示或隐藏客户，点击拜访点可查看客户证据。
            </HelpTip></span>
          </div>
        </template>
        <el-tabs v-model="segTab">
          <el-tab-pane v-for="s in data.segments" :key="s.id" :label="s.name" :name="s.id">
            <template v-if="segTab === s.id">
              <div v-if="!scoreLines.length" class="muted">该客群暂无带日期的拜访记录。</div>
              <template v-else>
                <div v-if="singleVisitOnly" class="chart-title">每家客户目前只有一个拜访日期，新增不同日期的拜访后即可连线。</div>
                <EChart :option="scoreOption" height="340px" @click="goCustomer" />
              </template>
            </template>
          </el-tab-pane>
        </el-tabs>
      </el-card>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import { store } from '../store'
import { trendOption, type CustomerScores } from '../customerScores'
import EChart from '../components/EChart.vue'
import HelpTip from '../components/HelpTip.vue'

const router = useRouter()
const route = useRoute()
const data = ref<any>(null)
const advice = ref<any>(null)
const segTab = ref('')

const SEG_COLORS = ['#1f6feb', '#2f9e44', '#d9480f', '#0b7285', '#9c6b00', '#868e96']
const OUTCOME_COLORS: Record<string, string> = { up: '#2f9e44', same: '#909399', none: '#e6a23c', neg: '#f56c6c', pending: '#7795bf' }
const OUTCOME_KEYS = ['up', 'same', 'none', 'neg', 'pending']

function fmtNum(v: any) { return v === undefined || v === null ? '—' : Number(v).toFixed(1).replace(/\.0$/, '') }
function outcomeColor(k: string | null) { return k ? OUTCOME_COLORS[k] : '#c0c4cc' }
function statusType(s: string) { return s === '已完成' ? 'success' : s === '部分完成' ? 'warning' : 'info' }
const segColor = (sid: string) => SEG_COLORS[Math.max(0, (data.value?.segments || []).findIndex((s: any) => s.id === sid)) % SEG_COLORS.length]
const roundLabels = computed(() => (data.value?.rounds || []).map((r: any) => `第${r.round}轮 ${r.as_of.slice(5)}`))
const executedTotal = computed(() => OUTCOME_KEYS.reduce((n, k) => n + (data.value?.outcome_totals?.[k] || 0), 0))
const changeRows = computed(() => {
  const rows = (data.value?.score_changes || []).filter((x: any) => x.delta !== 0)
  const up = rows.filter((x: any) => x.delta > 0).slice(0, 5)
  const down = rows.filter((x: any) => x.delta < 0).slice(-5)
  return [...down.reverse(), ...up.reverse()]  // 从小到大：横向条形图里上升最多的在最上面
})

const axisText = { color: '#687787' }
const spendOption = computed(() => ({
  tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' }, valueFormatter: (v: number) => `${v} 万` },
  legend: { top: 0 },
  grid: { left: 40, right: 12, top: 30, bottom: 24 },
  xAxis: { type: 'category', data: roundLabels.value, axisLabel: axisText },
  yAxis: { type: 'value', name: '万元', axisLabel: axisText },
  series: (data.value?.segments || []).map((s: any) => ({
    name: s.name, type: 'bar', stack: 'spend', color: segColor(s.id), barMaxWidth: 36,
    data: data.value.rounds.map((r: any) => r.budget_by_segment[s.id] || 0),
  })),
}))
const donutOption = computed(() => ({
  tooltip: { trigger: 'item', formatter: '{b}：{c} 个（{d}%）' },
  legend: { bottom: 0 },
  series: [{
    type: 'pie', radius: ['45%', '70%'], center: ['50%', '45%'], label: { formatter: '{b} {c}' },
    data: OUTCOME_KEYS.map(k => ({ name: data.value.outcome_labels[k], value: data.value.outcome_totals[k], itemStyle: { color: OUTCOME_COLORS[k] } })),
  }],
}))
const roundOutcomeOption = computed(() => ({
  tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
  legend: { top: 0 },
  grid: { left: 30, right: 10, top: 30, bottom: 24 },
  xAxis: { type: 'category', data: roundLabels.value, axisLabel: axisText },
  yAxis: { type: 'value', minInterval: 1, axisLabel: axisText },
  series: [
    ...OUTCOME_KEYS.map(k => ({
      name: data.value.outcome_labels[k], type: 'bar', stack: 'o', color: OUTCOME_COLORS[k], barMaxWidth: 36,
      data: data.value.rounds.map((r: any) => r.outcomes[k]),
    })),
    { name: '未执行', type: 'bar', stack: 'o', color: '#e4e7ed', barMaxWidth: 36,
      data: data.value.rounds.map((r: any) => r.actions - r.executed) },
  ],
}))
const changeOption = computed(() => ({
  tooltip: {
    trigger: 'item',
    formatter: (p: any) => {
      const x = changeRows.value[p.dataIndex]
      return `${x.customer_name} ${x.customer_id}<br/>${x.from_date} 得分 ${x.before} → ${x.to_date} 得分 ${x.after}<br/>变化 ${x.delta > 0 ? '+' : ''}${x.delta}`
    },
  },
  grid: { left: 110, right: 30, top: 10, bottom: 20 },
  xAxis: { type: 'value', axisLabel: axisText },
  yAxis: { type: 'category', data: changeRows.value.map((x: any) => `${x.customer_id} ${x.customer_name}`), axisLabel: axisText },
  series: [{
    type: 'bar', barMaxWidth: 18,
    data: changeRows.value.map((x: any) => ({ value: x.delta, customer_id: x.customer_id, itemStyle: { color: x.delta > 0 ? '#2f9e44' : '#f56c6c' } })),
    label: { show: true, position: 'right', formatter: (p: any) => (p.value > 0 ? `+${p.value}` : `${p.value}`) },
  }],
}))
const stageOption = computed(() => {
  const st = data.value.stages
  const STAGE_COLORS = ['#c0c4cc', '#a5d8ff', '#74c0fc', '#4dabf7', '#228be6', '#1864ab']
  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { top: 0 },
    grid: { left: 70, right: 16, top: 34, bottom: 20 },
    xAxis: { type: 'value', minInterval: 1, name: '家', axisLabel: axisText },
    yAxis: { type: 'category', data: st.rows.map((r: any) => r.name), axisLabel: axisText },
    series: [...st.stages].sort((a: any, b: any) => a.id.localeCompare(b.id)).map((s: any, i: number) => ({
      name: `${s.id} ${s.name}`, type: 'bar', stack: 'stage', color: STAGE_COLORS[i % STAGE_COLORS.length], barMaxWidth: 26,
      data: st.rows.map((r: any) => r.counts[s.id] || 0),
    })),
  }
})
const scoreLines = computed<CustomerScores[]>(() =>
  (data.value?.score_lines?.[segTab.value] || []).filter((c: CustomerScores) => c.points.length),
)
const singleVisitOnly = computed(() => scoreLines.value.every(c => c.points.length === 1))
const scoreOption = computed(() => trendOption(scoreLines.value, data.value?.analysis_dates || []))

function goCustomer(p: any) {
  const cid = p?.data?.customer_id
  if (cid) router.push({ path: '/evidence', query: { customer: cid } })
}

onMounted(async () => {
  data.value = await api.get('/api/cockpit')
  segTab.value = data.value.segments[0]?.id || ''
  if (route.hash === '#customer-scores') {
    await nextTick()
    document.getElementById('customer-scores')?.scrollIntoView({ block: 'start' })
  }
  advice.value = await api.get('/api/cockpit/advice').catch(() => ({ text: '建议暂时生成不了，请稍后刷新。', source: 'rule' }))
})
</script>

<style scoped>
.block { margin-bottom: 16px; }
.grid-2.tight { gap: 8px; }
.chart-title { font-size: 13px; color: #344050; margin-bottom: 4px; }
.items { padding: 4px 16px; }
.quote-inline { font-size: 12px; color: #606266; }
.item-line { display: flex; gap: 8px; align-items: center; font-size: 13px; margin: 6px 0; }
.next-line { display: flex; gap: 8px; align-items: baseline; margin: 6px 0 10px; }
.kpi-val { font-size: 28px; font-weight: 650; color: var(--lc-primary); }
.paused { font-size: 13px; margin: 6px 0; }
.verdicts { display: flex; gap: 14px; font-size: 13px; margin-bottom: 8px; flex-wrap: wrap; }
.advice { margin-top: 14px; }
.small { font-size: 12px; }
a { color: #1f5fac; }
</style>
