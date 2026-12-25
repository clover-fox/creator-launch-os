<template>
  <div class="page">
    <div class="toolbar">
      <h2 class="page-title">达人机会池 <HelpTip label="达人机会池">
        规则根据合作证据逐条判出每位达人的阶段、建议和依据。上方看阶段分布，下表展开后可查看八个维度和核实任务。
      </HelpTip></h2>
      <span class="spacer" />
      <span class="muted">判定日 {{ data?.as_of }} · 规则版本 {{ data?.rules_version }}</span>
    </div>
    <el-card v-if="data" class="flow-card">
      <div class="flow-head">
        <span class="card-title">客户走到哪一步 <HelpTip label="阶段图">
          点阶段可筛选客户，点客户编号跳到对应表格行。颜色表示建议的主行动。
        </HelpTip></span>
        <span class="spacer" />
        <el-button size="small" :type="stageFilter ? 'default' : 'primary'" plain @click="stageFilter = ''">全部</el-button>
      </div>
      <div class="flow">
        <template v-for="(n, i) in nodes" :key="n.name">
          <div v-if="i > 0" class="flow-arrow">
            <div class="flow-need">{{ n.need }}</div>
            <div class="flow-line" />
          </div>
          <div class="flow-node" :class="{ active: stageFilter === n.name, empty: !n.customers.length }"
               role="button" tabindex="0" @click="toggleStage(n.name)" @keydown.enter="toggleStage(n.name)">
            <div class="flow-name">{{ n.name }}</div>
            <div class="flow-count">{{ n.customers.length }} 家</div>
            <div class="flow-chips">
              <el-tooltip v-for="c in n.customers" :key="c.customer_id" placement="top"
                          :content="`${c.name} · ${ACTION_PLAIN[c.kind]?.short ?? c.kind}`">
                <span class="chip" :style="{ background: ACTION_PLAIN[c.kind]?.color ?? '#909399' }"
                      @click.stop="locate(c.customer_id)">{{ c.customer_id }}</span>
              </el-tooltip>
            </div>
          </div>
        </template>
      </div>
      <div class="flow-legend">
        <span class="muted">建议主行动</span>
        <span v-for="(a, kind) in ACTION_PLAIN" :key="kind" class="legend-item">
          <i :style="{ background: a.color }" />{{ a.short }}
        </span>
      </div>
    </el-card>
    <el-card v-loading="!data">
      <div class="toolbar">
        <el-radio-group v-model="segment" size="small">
          <el-radio-button value="">全部</el-radio-button>
          <el-radio-button v-for="s in store.segments" :key="s.id" :value="s.id">{{ s.name }}</el-radio-button>
        </el-radio-group>
        <el-tag v-if="stageFilter" closable size="small" @close="stageFilter = ''">只看：{{ stageFilter }}</el-tag>
        <span class="muted">{{ rows.length }} 家客户</span>
      </div>
      <el-table ref="tableEl" :data="rows" row-key="customer_id" :expand-row-keys="expanded" :row-class-name="rowClass" size="small" border>
        <el-table-column type="expand">
          <template #default="{ row }">
            <div class="detail">
              <div v-if="customerStatus[row.customer_id]" class="muted">最近一次拜访的记录状态 · {{ customerStatus[row.customer_id] }}</div>
              <div class="dimensions">
                <div v-for="(d, code) in row.dimensions" :key="code" class="dimension">
                  <div class="muted">{{ d.name }} <small class="code">{{ code }}</small></div>
                  <template v-if="scoped(row, code).length">
                    <!-- M 按动作、B 按项目和预算周期逐条列出，避免把某个动作的等级当成客户整体状态 -->
                    <div v-for="item in scoped(row, code)" :key="item.key" class="scoped">
                      <span class="scope">{{ item.scope_label }}：</span>{{ item.value === 0 ? UNKNOWN_TEXT : item.label }}
                      <span v-if="item.refused" class="muted">（已拒绝）</span>
                      <span v-else-if="item.backfill_until" class="muted">（约定日已过，{{ item.backfill_until }} 前补录执行结果）</span>
                      <span v-else-if="item.agreed_date && item.value === 2" class="muted">（约定 {{ item.agreed_date }}）</span>
                    </div>
                  </template>
                  <div v-else :class="{ unknown: d.value === 0 }">{{ d.value === 0 ? UNKNOWN_TEXT : d.label }}</div>
                  <div v-if="tagText(d.tags)" class="muted">{{ tagText(d.tags) }}</div>
                </div>
              </div>
              <div v-if="row.conflicts.length" class="muted">说法有冲突，先按「还不确定」处理：{{ row.conflicts.join('；') }}</div>
              <div v-for="n in row.superseded_notes" :key="n" class="muted">后来的说法替换了旧说法：{{ n }}</div>
              <div v-if="row.reason" class="muted">{{ row.reason }}</div>
              <div v-for="n in row.notes" :key="n" class="muted">{{ n }}</div>
              <strong>同时派出去问的问题 <HelpTip label="核实任务星号">★ 表示问清后才能过下一道关。</HelpTip></strong>
              <el-table :data="[...row.tasks].sort((a, b) => a.priority - b.priority)" size="small" empty-text="暂时没有要去问的问题">
                <el-table-column label="问什么" min-width="320">
                  <template #default="{ row: task }"><span v-if="task.star" class="star">★ </span>{{ task.question }}</template>
                </el-table-column>
                <el-table-column prop="ask_role" label="建议问的职务" min-width="135" />
                <el-table-column label="负责团队" width="110">
                  <template #default="{ row: task }">{{ task.dispatch ? task.team : '在总部问一次' }}</template>
                </el-table-column>
                <el-table-column prop="due_date" label="期限" width="114" />
                <el-table-column label="问了没有" width="108">
                  <template #default="{ row: task }">{{ task.dispatch ? touchLabel(task.touch_status) : '总部共用' }}</template>
                </el-table-column>
              </el-table>
              <div class="links">
                <router-link :to="{ path: '/evidence', query: { customer: row.customer_id } }">在证据台账看这家的八个维度 →</router-link>
                <router-link :to="{ path: '/evidence', query: { customer: row.customer_id, tab: 'quotes' } }">看这家客户的全部原话和校验记录 →</router-link>
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="客户" min-width="150">
          <template #default="{ row }">{{ row.name }} <span class="code">{{ row.customer_id }}</span></template>
        </el-table-column>
        <el-table-column label="客户得分" width="140" align="center">
          <template #header>
            客户得分 <HelpTip label="客户得分">原始分（八个维度相加）乘客群权重得到客户得分，用于方案排序。权重可在证据台账中调整。阶段和主行动按原始证据判定。</HelpTip>
          </template>
          <template #default="{ row }">
            <ScoreCell :raw="row.raw_score ?? row.rank" :weight="row.weight ?? 1" :score="row.score ?? row.rank" />
          </template>
        </el-table-column>
        <el-table-column prop="stage" label="走到哪一步" min-width="150">
          <template #default="{ row }">
            <span class="stage-name">{{ row.stage_name }}</span>
          </template>
        </el-table-column>
        <el-table-column label="系统建议现在做什么 · 为什么" min-width="420">
          <template #header>系统建议现在做什么 · 为什么 <HelpTip label="系统建议">
            「推进」表示这个动作已过关。具体投给谁、花多少，由<router-link to="/analysis">方案分析</router-link>按本阶段资源排定，生成即生效。{{ UNKNOWN_HINT }}
          </HelpTip></template>
          <template #default="{ row }">
            <div class="act">
              <el-tag size="small" :style="actionTagStyle(row.kind)" effect="plain">{{ row.kind }}</el-tag>
              <span>{{ actionPlain(row.kind, row.label, actName) }}</span>
              <HelpTip v-if="row.label !== row.kind" label="规则原文">{{ row.label }}</HelpTip>
            </div>
            <div class="why">为什么：{{ why(row) }}</div>
            <div v-if="nextAsk(row)" class="why">先去问：{{ nextAsk(row) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="要去问的问题" width="100" align="center">
          <template #default="{ row }">{{ row.tasks.filter((t: any) => t.dispatch).length }} 个</template>
        </el-table-column>
        <el-table-column label="生效方案里的动作" min-width="170">
          <template #default="{ row }">
            <div v-for="aid in row.planned || []" :key="aid">{{ actName(aid) }} <span class="muted">执行中</span></div>
            <div v-for="aid in row.done || []" :key="'d' + aid">{{ actName(aid) }} <span class="muted">已反馈</span></div>
            <span v-if="!(row.planned || []).length && !(row.done || []).length" class="muted">没有</span>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { api } from '../api'
import { ACTION_PLAIN, UNKNOWN_HINT, UNKNOWN_TEXT, actionPlain, actionTagStyle, touchLabel } from '../labels'
import { actName, loadRefs, store } from '../store'
import ScoreCell from '../components/ScoreCell.vue'
import HelpTip from '../components/HelpTip.vue'
import { evidenceStatus } from '../evidenceStatus'

const route = useRoute()
const data = ref<any>(null)
const evidence = ref<any[]>([])
const customerStatus = computed(() => Object.fromEntries(store.customers.map(c => [c.id, c.status])))
/** 原因一行：先引用这家客户当前有效证据的纪要原文（谁说的、哪天、哪种来源），没有原文再说明为什么没有。
 *  原文没写是谁说的，就写“原文未写明”；来源是销售周报的，写“销售周报写”。 */
function why(row: any): string {
  const live = evidence.value.filter(e => e.customer_id === row.customer_id && evidenceStatus(e, data.value?.as_of) === '算数')
    .sort((a, b) => Math.abs(b.value) - Math.abs(a.value))
  const seen = new Set<string>()
  const quotes: Record<string, string[]> = {}
  let count = 0
  for (const e of live) {
    if (e.kind === 'defer' || seen.has(e.quote) || count >= 2) continue  // 暂缓的原文已写在主行动原因里
    seen.add(e.quote)
    count++
    const who = e.speaker_role || e.speaker || '说话人原文未写明'
    const head = e.source_type === '销售周报' ? '销售周报写' : '纪要原文'
    ;(quotes[head] ||= []).push(`「${e.quote}」（${[who, e.fact_date, e.source_grade].filter(Boolean).join('，')}）`)
  }
  const parts = []
  if (row.reason) parts.push(row.reason)
  if (count) parts.push(...Object.entries(quotes).map(([head, qs]) => `${head} ${qs.join('；')}`))
  else {
    const nr = row.no_response || {}
    const how = nr.notes?.length ? `（${nr.notes.join('；')}）` : nr.unnamed ? '（联系对象原文未写明）' : ''
    parts.push(nr.logged ? `还没有纪要原文；联系记录里记了 ${nr.logged} 次${how}，有效 ${nr.valid_contacts} 次，满 ${nr.required} 次才归档` : '还没有纪要原文')
  }
  return parts.join('；')
}
function nextAsk(row: any): string {
  const t = [...(row.tasks || [])].filter((x) => x.dispatch).sort((a, b) => Number(b.star) - Number(a.star) || a.priority - b.priority)[0]
  return t ? `${t.question}（建议问${t.ask_role}，${t.team}负责）` : ''
}
const segment = ref('')
const expanded = ref<string[]>([])
const stageFilter = ref('')
const highlight = ref('')
const tableEl = ref<any>(null)
const rows = computed<any[]>(() => (data.value?.customers || []).filter((row: any) =>
  (!segment.value || row.segment_id === segment.value) && (!stageFilter.value || row.stage_name === stageFilter.value)))
/** 节点图：阶段名称、顺序和每一步的条件都来自规则（接口的 stage_steps），客户按编号排。 */
const nodes = computed<any[]>(() => (data.value?.stage_steps || []).map((s: any) => ({
  ...s,
  customers: (data.value?.customers || []).filter((c: any) => c.stage_name === s.name)
    .sort((a: any, b: any) => a.customer_id.localeCompare(b.customer_id)),
})))
function toggleStage(name: string) {
  stageFilter.value = stageFilter.value === name ? '' : name
}
/** 点客户编号：表格里看不到这家时先清掉筛选，再滚到那一行并高亮。 */
async function locate(cid: string) {
  if (!rows.value.some((r: any) => r.customer_id === cid)) {
    segment.value = ''
    stageFilter.value = ''
  }
  highlight.value = cid
  await nextTick()
  const el = tableEl.value?.$el?.querySelector(`tr.cid-${cid}`)
  el?.scrollIntoView({ behavior: 'smooth', block: 'center' })
}
function rowClass({ row }: { row: any }) {
  return `cid-${row.customer_id}` + (row.customer_id === highlight.value ? ' row-highlight' : '')
}
function scoped(row: any, code: string | number): any[] {
  return code === 'M' ? row.m_items || [] : code === 'B' ? row.b_items || [] : []
}
function tagText(tags: Record<string, string>) {
  return ['role_level', 'method', 'competitor_status', 'credibility', 'end_date']
    .map(key => tags[key]).filter(Boolean).join(' · ')
}
async function load() {
  ;[data.value, evidence.value] = await Promise.all([api.get('/api/qualification'), api.get('/api/qualification/evidence')])
  expanded.value = route.query.customer ? [String(route.query.customer)] : ['C09']
}
watch(() => store.version, load)
onMounted(async () => {
  await loadRefs()
  await load()
})
</script>

<style scoped>
.detail { background: #f7faff; padding: 16px 18px; display: grid; gap: 12px; }
.dimensions { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
.dimension { background: white; border: 1px solid #dce7f5; border-radius: 6px; padding: 8px 10px; color: #193c61; font-weight: 600; }
.dimension .muted, .unknown { font-weight: 400; color: #66758a; }
.stage-name { color: #193c61; margin-right: 6px; }
.code { color: #8a97a8; font-size: 12px; font-weight: 400; white-space: nowrap; }
.act { display: flex; gap: 8px; align-items: baseline; font-weight: 600; color: #193c61; }
.act .el-tag { flex: none; }
.why { font-size: 13px; color: #355471; line-height: 1.6; margin-top: 2px; }
.star { color: #8a5613; }
.scoped { font-size: 13px; line-height: 1.6; }
.scoped .scope { font-weight: 400; color: #526174; }
.detail a { color: #1f5fac; width: fit-content; }
.links { display: flex; gap: 20px; flex-wrap: wrap; }
.flow-head { display: flex; gap: 10px; align-items: center; margin-bottom: 12px; }
.flow-head .spacer { flex: 1; }
.flow { display: flex; align-items: stretch; overflow-x: auto; padding-bottom: 4px; }
.flow-node { flex: 1 1 0; min-width: 132px; border: 1px solid #c9d8ea; border-radius: 8px; padding: 10px; background: #fff;
  cursor: pointer; display: flex; flex-direction: column; gap: 4px; transition: border-color .15s, box-shadow .15s; }
.flow-node:hover { border-color: #1f6feb; }
.flow-node.active { border-color: #1f6feb; box-shadow: 0 0 0 2px #1f6feb33; background: #f4f8ff; }
.flow-node.empty { background: #fafbfc; }
.flow-name { font-weight: 600; color: #193c61; font-size: 13px; line-height: 1.4; }
.flow-count { font-size: 20px; font-weight: 600; color: #193c61; }
.flow-node.empty .flow-count, .flow-node.empty .flow-name { color: #8a97a8; }
.flow-chips { display: flex; flex-wrap: wrap; gap: 4px; }
.chip { color: #fff; font-size: 12px; line-height: 20px; padding: 0 6px; border-radius: 10px; cursor: pointer; font-variant-numeric: tabular-nums; }
.chip:hover { outline: 2px solid #193c6155; }
.flow-arrow { flex: 0 0 120px; display: flex; flex-direction: column; justify-content: center; padding: 0 6px; }
.flow-need { font-size: 12px; color: #355471; line-height: 1.45; text-align: center; margin-bottom: 4px; }
.flow-line { position: relative; height: 2px; background: #8aa4c2; margin-right: 6px; }
.flow-line::after { content: ''; position: absolute; right: -7px; top: -5px; border-left: 8px solid #8aa4c2;
  border-top: 6px solid transparent; border-bottom: 6px solid transparent; }
.flow-legend { display: flex; gap: 14px; flex-wrap: wrap; align-items: center; margin-top: 12px; font-size: 12px; color: #526174; }
.legend-item { display: inline-flex; align-items: center; gap: 4px; }
.legend-item i { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
:deep(.el-table .row-highlight > td.el-table__cell) { background: #fff4d6 !important; transition: background .3s; }
</style>
