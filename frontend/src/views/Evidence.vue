<template>
  <div class="page">
    <div class="toolbar title-bar">
      <h2 class="page-title">证据台账 <HelpTip label="证据台账">
        <div>查看每家客户八个维度的等级和原话。原话来自<router-link to="/data?tab=customers">客户明细</router-link>，由 AI 或人工抽取，再由规则校验。</div>
        <div>回放样本的抽取结果提前准备，用于演示校验。新增拜访会实时调用 AI。</div>
        <div>悬停等级看含义，点格子看原话。纪要未写说话人时显示「原文未写明」。</div>
      </HelpTip></h2>
      <span class="spacer" />
      <el-button type="primary" plain size="small" @click="weightOpen = true">客群权重</el-button>
    </div>
    <SegmentWeightDialog v-model="weightOpen" />
    <el-tag v-if="hasFixture" class="fixture-note" type="info" size="small" effect="plain">含回放样本</el-tag>
    <div v-if="quals.length" class="totals">
      {{ quals.length }} 家客户 × 8 个维度 = <b>{{ quals.length * 8 }}</b> 格，已证明 <b class="ok">{{ provenCells }}</b> 格，还不确定 <b class="unk">{{ quals.length * 8 - provenCells }}</b> 格
    </div>
    <el-tabs v-model="tab" @tab-change="onTab">
      <el-tab-pane label="八个维度等级表" name="grid">
        <el-card v-loading="!quals.length">
          <div class="toolbar">
            <el-radio-group v-model="segment" size="small">
              <el-radio-button value="">全部</el-radio-button>
              <el-radio-button v-for="s in store.segments" :key="s.id" :value="s.id">{{ s.name }}</el-radio-button>
            </el-radio-group>
            <span class="spacer" />
            <span class="legend">
              <span class="cell lv-high">2</span>2 级及以上
              <span class="cell lv-low">1</span>1 级
              <span class="cell lv-unk">?</span>{{ UNKNOWN_TEXT }}
              <span class="cell lv-neg">-1</span>否定
              <span class="cell lv-block">-3</span>阻断
            </span>
          </div>
          <el-table ref="tableRef" :data="gridRows" row-key="id" size="small" border :row-class-name="rowClass"
                    :default-sort="{ prop: 'score', order: 'descending' }" show-summary :summary-method="summary"
                    @sort-change="() => nextTick(scrollToFocus)">
            <el-table-column prop="id" label="客户" min-width="170" sortable fixed>
              <template #default="{ row }"><span class="code">{{ row.id }}</span> {{ row.name }}</template>
            </el-table-column>
            <el-table-column v-for="d in DIMS" :key="d.code" :prop="d.code" align="center" min-width="101" sortable class-name="dim-column" label-class-name="dim-header"
                             :sort-method="(a: any, b: any) => a.cells[d.code].value - b.cells[d.code].value">
              <template #header>
                <span class="dim-title">{{ d.name }}</span><HelpTip :label="d.name">{{ d.question }}</HelpTip>
              </template>
              <template #default="{ row }">
                <el-tooltip placement="top" :show-after="150">
                  <template #content>
                    <div v-for="line in row.cells[d.code].hover" :key="line">{{ line }}</div>
                  </template>
                  <span class="cell" :class="lvClass(row.cells[d.code].value)" role="button" tabindex="0" :aria-label="`${row.name} ${d.name}原话`" @click="openCell(row, d)"
                    @keydown.enter.prevent="openCell(row, d)" @keydown.space.prevent="openCell(row, d)">
                    {{ row.cells[d.code].value === 0 ? '?' : row.cells[d.code].value }}
                  </span>
                </el-tooltip>
              </template>
            </el-table-column>
            <!-- 同分按编号：表格倒序时会把比较结果整个反过来，所以编号这里反着比，倒序后正好从小到大 -->
            <el-table-column prop="score" align="center" width="148" sortable fixed="right"
                             :sort-method="(a: any, b: any) => a.score - b.score || b.id.localeCompare(a.id)">
              <template #header>
                客户得分 <HelpTip label="客户得分">{{ SCORE_HINT }}</HelpTip>
              </template>
              <template #default="{ row }">
                <ScoreCell :raw="row.raw" :weight="row.weight" :score="row.score" />
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </el-tab-pane>

      <el-tab-pane label="全部原话" name="quotes">
        <el-card>
          <div class="toolbar">
            <span class="card-title">每一句原话，以及它现在算不算数</span>
            <el-select v-model="filter" clearable filterable placeholder="全部客户" style="width: 190px">
              <el-option v-for="id in customerIds" :key="id" :label="custName(id)" :value="id" />
            </el-select>
          </div>
          <el-table :data="rows" size="small" border empty-text="这家客户还没有原话记录">
            <el-table-column type="expand">
              <template #default="{ row }">
                <div class="checks">
                  <el-tag v-if="row.origin === 'fixture'" type="info" size="small">回放样本</el-tag>
                  <el-tag v-if="row.simulated" type="warning" size="small">来自模拟反馈</el-tag>
                  <div>{{ extractionText(row) }}</div>
                  <div v-for="check in row.checks" :key="check">{{ check }}</div>
                  <div v-if="row.status_note">{{ row.status_note }}</div>
                  <div v-if="row.parent_id">上一版证据 #{{ row.parent_id }}</div>
                  <div v-if="row.visit_id">抽自客户明细记录 #{{ row.visit_id }}</div>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="客户" width="140"><template #default="{ row }">{{ custName(row.customer_id) }}</template></el-table-column>
            <el-table-column label="记成哪一方面、哪一级" min-width="210">
              <template #default="{ row }">{{ levelText(row) }} <span v-if="row.scope_label" class="muted">· {{ row.scope_label }}</span>
                <el-tag v-if="row.origin === 'manual'" size="small">手动抽取</el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="quote" label="纪要原文（连续原句）" min-width="230" />
            <el-table-column label="怎么拿到的 · 谁说的" min-width="140">
              <template #default="{ row }">{{ row.source_grade }} <span class="muted">{{ whoText(row) }}</span></template>
            </el-table-column>
            <el-table-column prop="fact_date" label="说的日期" width="108" />
            <el-table-column label="有效到" width="118">
              <template #header>有效到 <HelpTip label="证据有效期">已完成的动作（下一步承诺 3 级）没有有效期。</HelpTip></template>
              <template #default="{ row }"><ValidUntil :row="row" /></template>
            </el-table-column>
            <el-table-column label="现在算不算数" min-width="170">
              <template #default="{ row }">{{ evidenceStatus(row, store.status?.decision_date) }} <span class="muted">第 {{ row.version }} 版</span>
                <div v-if="row.status !== 'ACTIVE' && row.status_note" class="muted">{{ row.status_note }}</div>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="80">
              <template #default="{ row }">
                <el-button v-if="row.status === 'ACTIVE'" text type="danger" size="small" @click="withdraw(row)">撤回</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <el-drawer v-model="drawerOpen" size="min(520px, 100vw)" :title="drawer ? `${custName(drawer.customer)} · ${drawer.dim.name}` : ''">
      <template #header="{ titleId }"><div v-if="drawer" :id="titleId" class="el-drawer__title">
        {{ custName(drawer.customer) }} · {{ drawer.dim.name }} <HelpTip :label="drawer.dim.name">{{ drawer.dim.question }}</HelpTip>
      </div></template>
      <template v-if="drawer">
        <div class="drawer-head">
          <span class="cell" :class="lvClass(drawerCell.value)">{{ drawerCell.value === 0 ? '?' : drawerCell.value }}</span>
          <div>
            <div v-for="line in drawerCell.hover" :key="line">{{ line }}</div>

          </div>
        </div>
        <template v-if="drawerEvidence.length">
          <div v-for="e in drawerEvidence" :key="e.id" class="ev" :class="{ dead: evidenceStatus(e, store.status?.decision_date) !== '算数' }">
            <div class="ev-top">
              <b>{{ levelText(e) }}</b><span v-if="e.scope_label" class="muted"> · {{ e.scope_label }}</span>
              <el-tag v-if="e.origin === 'manual'" size="small">手动抽取</el-tag>
              <el-tag v-else-if="e.origin === 'fixture'" size="small" type="info">回放样本</el-tag>
              <el-tag v-if="e.simulated" size="small" type="warning">模拟</el-tag>
              <HelpTip label="校验与证据版本">
                <div>{{ extractionText(e) }}</div>
                <div v-for="check in e.checks" :key="check">{{ check }}</div>
                <div v-if="e.status === 'ACTIVE' && e.status_note">{{ e.status_note }}</div>
                <div v-if="e.parent_id">上一版证据 #{{ e.parent_id }}</div>
                <div v-if="e.visit_id">客户明细记录 #{{ e.visit_id }}</div>
              </HelpTip>
              <el-tag size="small" :type="evidenceStatus(e, store.status?.decision_date) === '算数' ? 'success' : 'info'">{{ evidenceStatus(e, store.status?.decision_date) }}</el-tag>
              <span class="muted">第 {{ e.version }} 版</span>
              <span class="spacer" />
              <el-button v-if="e.status === 'ACTIVE'" text type="danger" size="small" @click="withdraw(e)">撤回</el-button>
            </div>
            <div class="quote">「{{ e.quote || '（没有可用原话）' }}」</div>
            <div class="ev-meta">
              <span>谁说的：{{ whoText(e) }}</span>
              <span>怎么拿到的：{{ e.source_grade }}<template v-if="e.source_type">（{{ e.source_type }}）</template></span>
              <span>说的日期：{{ e.fact_date || '—' }}</span>
              <span>有效到：<ValidUntil :row="e" /></span>
            </div>
            <div v-if="e.status !== 'ACTIVE' && e.status_note" class="muted">{{ e.status_note }}</div>
          </div>
        </template>
        <template v-else>
          <el-empty description="还没有证据" :image-size="70" />
          <div v-if="drawerTasks.length" class="asks">
            <strong>要去问的核实问题</strong>
            <div v-for="t in drawerTasks" :key="t.id ?? t.key" class="ask">
              <span v-if="t.star" class="star">★ </span>{{ t.question }}
              <div class="muted">建议问的职务：{{ t.ask_role }} · {{ t.dispatch ? `${t.team}负责` : '在总部问一次' }}<template v-if="t.due_date"> · {{ t.due_date }} 前</template></div>
            </div>
          </div>
          <div v-else class="muted">这家客户在这个维度上暂时没有派出核实问题。</div>
        </template>
      </template>
    </el-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import { bump, custName, loadRefs, store } from '../store'
import { DIMS, UNKNOWN_TEXT } from '../labels'
import { evidenceStatus } from '../evidenceStatus'
import ValidUntil from '../components/ValidUntil.vue'
import HelpTip from '../components/HelpTip.vue'
import ScoreCell from '../components/ScoreCell.vue'
import SegmentWeightDialog from '../components/SegmentWeightDialog.vue'

/** 谁说的：只显示原文里写出的职务；原文没写就如实显示 */
function whoText(e: any): string {
  return e.speaker_role || e.speaker || '原文未写明'
}

type Dim = (typeof DIMS)[number]
const SCORE_HINT = '原始分 = 这一行八个数相加；得分 = 原始分 × 这家客户所在客群的权重（右上角「客群权重」里改）。排方案时，「下一步承诺」取对应动作那一项，所以方案里的分可能和这里不同；能不能投看客户分级的过关条件，不受权重影响。'
const weightOpen = ref(false)

const route = useRoute()
const router = useRouter()
const evidence = ref<any[]>([])
const hasFixture = computed(() => evidence.value.some(e => e.origin === 'fixture'))
const quals = ref<any[]>([])
const TABS = ['grid', 'quotes']
const tabOf = (t: unknown) => (TABS.includes(String(t)) ? String(t) : 'grid')  // 旧链接里的已删页签回到等级表
const tab = ref(tabOf(route.query.tab))
const filter = ref(String(route.query.customer || ''))
const focus = ref(String(route.query.customer || ''))
const segment = ref('')
const tableRef = ref()

const levelText = (row: any) => String(row.level_label || '').replace(/ · 未知$/, ` · ${UNKNOWN_TEXT}`)
function extractionText(row: any) {
  const value = row.origin === 'manual' ? `人工判定 ${row.extraction.manual.value} 级`
    : `两次独立抽取的取值 ${(row.runs || []).map((v: any) => v ?? '没抽到').join(' / ')}`
  return `证据 #${row.id} · ${value} · 规则版本 ${row.rules_version}`
}
const lvClass = (v: number) => v >= 2 ? 'lv-high' : v === 1 ? 'lv-low' : v === 0 ? 'lv-unk' : v <= -3 ? 'lv-block' : 'lv-neg'
const levelLine = (value: number, label: string) => value === 0 ? `? ${UNKNOWN_TEXT}` : `${value} ${label}`

/** 一格：数字 + 悬停文字。下一步承诺按承诺事项分别记，取最高一级；预算采购按项目和周期分别记时同样列出每一项 */
function cellOf(q: any, code: string) {
  const d = q.dimensions?.[code] || { value: 0, label: '' }
  const items: any[] = code === 'M' ? q.m_items || [] : code === 'B' ? q.b_items || [] : []
  if (!items.length) return { value: d.value, hover: [levelLine(d.value, d.label)] }
  const value = code === 'M' ? Math.max(...items.map(i => i.value)) : d.value
  const hover = items.map(i => `${i.scope_label} ${i.value === 0 ? `? ${UNKNOWN_TEXT}` : `${i.value} ${i.label}`}${i.refused ? '（已拒绝）' : ''}`)
  return { value, hover }
}
/** 客户得分 = 原始分（八个维度相加）× 客群权重；后端给出的为准，没有时按原始分、权重 1.0 */
function scoreOf(q: any, sum: number) {
  const raw = q.raw_score ?? sum
  const weight = q.weight ?? 1
  return { raw, weight, score: q.score ?? raw }
}
const allRows = computed(() => quals.value.map((q: any) => {
  const cells = Object.fromEntries(DIMS.map(d => [d.code, cellOf(q, d.code)])) as Record<string, { value: number; hover: string[] }>
  const flat = Object.fromEntries(DIMS.map(d => [d.code, cells[d.code].value]))
  return { id: q.customer_id, name: q.name, segment_id: q.segment_id, cells, ...flat,
    ...scoreOf(q, DIMS.reduce((s, d) => s + cells[d.code].value, 0)), q }
}))
const gridRows = computed(() => allRows.value.filter(r => !segment.value || r.segment_id === segment.value))
const provenCells = computed(() => allRows.value.reduce((n, r) => n + DIMS.filter(d => r.cells[d.code].value !== 0).length, 0))
function summary({ columns }: any) {
  return columns.map((col: any, i: number) => {
    if (i === 0) return `${UNKNOWN_TEXT}（家）`
    const d = DIMS.find(x => x.code === col.property)
    return d ? String(gridRows.value.filter(r => r.cells[d.code].value === 0).length) : ''
  })
}
const rowClass = ({ row }: any) => row.id === focus.value ? 'focus-row' : ''
function scrollToFocus() {
  if (!focus.value || tab.value !== 'grid') return
  const el = tableRef.value?.$el?.querySelector('.focus-row')
  el?.scrollIntoView({ block: 'center', behavior: 'smooth' })
}

const drawerOpen = ref(false)
const drawer = ref<{ customer: string; dim: Dim } | null>(null)
const drawerCell = computed(() => allRows.value.find(r => r.id === drawer.value?.customer)?.cells[drawer.value!.dim.code] || { value: 0, hover: [] })
const drawerEvidence = computed(() => !drawer.value ? [] : evidence.value
  .filter(e => e.customer_id === drawer.value!.customer && e.kind === 'dim' && e.dimension === drawer.value!.dim.code)
  .sort((a, b) => Number(evidenceStatus(b, store.status?.decision_date) === '算数') - Number(evidenceStatus(a, store.status?.decision_date) === '算数') || b.id - a.id))
const drawerTasks = computed(() => {
  if (!drawer.value) return []
  const code = drawer.value.dim.code
  const q = quals.value.find((x: any) => x.customer_id === drawer.value!.customer)
  return [...(q?.tasks || [])].filter((t: any) => (t.dims || []).includes(code) || String(t.key || '').startsWith(code))
    .sort((a: any, b: any) => a.priority - b.priority)
})
function openCell(row: any, dim: Dim) {
  focus.value = row.id
  drawer.value = { customer: row.id, dim }
  drawerOpen.value = true
}

const customerIds = computed(() => [...new Set([
  ...store.customers.map(c => c.id),
  ...evidence.value.map(row => row.customer_id),
])].sort())
const rows = computed(() => evidence.value.filter(r => !filter.value || r.customer_id === filter.value))

async function load() {
  const [ev, q] = await Promise.all([api.get('/api/qualification/evidence'), api.get('/api/qualification')])
  evidence.value = ev
  quals.value = q.customers || []
}
async function withdraw(row: any) {
  const reason = await ElMessageBox.prompt('写明为什么撤回。撤回后这句话不再算数，受影响的判定会自动重算', '撤回这条证据', {
    inputValidator: (value) => Boolean(value?.trim()) || '理由不能为空',
  }).catch(() => null)
  if (!reason) return
  await api.post(`/api/qualification/evidence/${row.id}/withdraw`, { reason: reason.value })
  ElMessage.success('已撤回并重算')
  bump()
  await load()
}
function onTab(name: string | number) {
  router.replace({ query: { ...route.query, tab: name === 'grid' ? undefined : String(name) } })
}
watch(() => [route.query.customer, route.query.tab], ([c, t]) => {
  filter.value = String(c || '')
  focus.value = String(c || '')
  tab.value = tabOf(t)
  nextTick(scrollToFocus)
})
watch(() => store.version, load)
onMounted(async () => {
  await loadRefs()
  await load()
  await nextTick()
  scrollToFocus()
})
</script>

<style scoped>
.fixture-note { margin-bottom: 10px; }
.totals { margin: -6px 0 10px; color: #355471; font-size: 14px; }
.totals b { font-size: 18px; margin: 0 2px; }
.totals .ok { color: #2f7d4f; }
.totals .unk { color: #8a97a8; }
.legend { display: inline-flex; align-items: center; gap: 4px; font-size: 12px; color: #526174; flex-wrap: wrap; }
.legend .cell { min-width: 24px; height: 20px; line-height: 20px; margin-left: 8px; cursor: default; font-size: 12px; }
.cell { display: inline-block; min-width: 38px; height: 26px; line-height: 26px; border-radius: 4px; font-weight: 600; text-align: center; cursor: pointer; padding: 0 6px; }
.cell:hover { outline: 2px solid #1f6feb; }
.legend .cell:hover { outline: none; }
.lv-high { background: #2f7d4f; color: #fff; }
.lv-low { background: #cdeed8; color: #1d5c34; }
.lv-unk { background: #f0f2f5; color: #a0a8b4; }
.lv-neg { background: #fbd5d5; color: #b42323; }
.lv-block { background: #9b1c1c; color: #fff; }
.dim-title { white-space: nowrap; flex-shrink: 0; }
:deep(.dim-header .cell) { display: flex; align-items: center; justify-content: center; padding: 0 2px; }
:deep(.dim-header .help-tip) { width: 24px; }
:deep(.dim-header .caret-wrapper) { flex: 0 0 12px; width: 12px; }
:deep(.dim-header .sort-caret) { left: 1px; }
.code { color: #8a97a8; font-size: 12px; }
.title-bar { margin-bottom: 4px; }
.title-bar .page-title { margin: 0; }
:deep(.focus-row) > td { background: #fff7e0 !important; }
:deep(.el-table__footer) td { font-weight: 600; color: #526174; }
.drawer-head { display: flex; gap: 12px; align-items: flex-start; margin-bottom: 14px; color: #193c61; font-weight: 600; }
.drawer-head .muted { font-weight: 400; margin-top: 2px; }
.drawer-head .cell { cursor: default; }
.ev { border: 1px solid #dce7f5; border-radius: 6px; padding: 10px 12px; margin-bottom: 10px; display: grid; gap: 6px; }
.ev.dead { background: #fafafa; }
.ev.dead .quote { opacity: 0.6; }
.ev-top { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; color: #193c61; }
.ev-top .spacer { flex: 1; }
.ev-meta { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 12px; color: #526174; }
.asks { display: grid; gap: 8px; color: #193c61; }
.ask { background: #f7faff; padding: 8px 10px; border-radius: 6px; font-size: 13px; }
.star { color: #8a5613; }
.checks { background: #f7faff; padding: 12px 18px; color: #355471; }
</style>
