<template>
  <div class="page">
    <div class="toolbar title-bar">
      <h2 class="page-title">基础数据 <HelpTip label="当前数据表">{{ cur.hint }}</HelpTip></h2>
      <span class="spacer" />
      <el-button type="danger" plain size="small" @click="resetOpen = true">重置演示数据</el-button>
    </div>
    <el-card>
      <div class="toolbar">
        <el-radio-group v-model="tab" size="default">
          <el-radio-button v-for="t in tables" :key="t.key" :value="t.key">{{ t.label }}</el-radio-button>
        </el-radio-group>
        <span class="spacer" />
        <el-button size="small" type="primary" @click="openAdd">{{ isCustomers ? '新增一行（记一次拜访）' : '新增一行' }}</el-button>
        <el-button size="small" tag="a" :href="`/api/data/export/${tab}.csv`">导出 CSV</el-button>
        <el-upload :show-file-list="false" accept=".csv" :http-request="doImport" style="display: inline-block">
          <el-button size="small">导入 CSV</el-button>
        </el-upload>
        <HelpTip label="CSV 导入">可先导出当前表的 CSV，按相同列名填写。客户明细可用同一客户 ID 新增多次拜访。修改已有拜访时保留记录号。</HelpTip>
      </div>
      <el-table :data="rows" size="small" border :row-key="isCustomers ? 'visit_id' : 'id'">
        <el-table-column v-for="col in cur.cols" :key="col.key" :label="col.label" :width="col.width" :min-width="col.minWidth" :fixed="isCustomers && col.key === 'id'">
          <template v-if="col.tip" #header>{{ col.label }}<HelpTip :label="col.label">{{ col.tip }}</HelpTip></template>
          <template #default="{ row }">
            <span v-if="col.key === 'id'" class="mono">{{ row.id }}</span>
            <el-switch v-else-if="col.type === 'bool'" v-model="row[col.key]" size="small" @change="save(row, col.key)" />
            <el-input-number v-else-if="col.type === 'num'" v-model="row[col.key]" size="small" :min="0" :step="col.step || 1" :precision="col.precision ?? 0" :value-on-clear="null" controls-position="right" style="width: 100%" placeholder="不限" @change="save(row, col.key)" />
            <el-select v-else-if="col.type === 'select'" v-model="row[col.key]" size="small" :clearable="col.clearable" :filterable="col.create" :allow-create="col.create" @change="save(row, col.key)">
              <el-option v-for="o in col.options()" :key="o.value" :label="o.label" :value="o.value" />
            </el-select>
            <el-date-picker v-else-if="col.type === 'date'" v-model="row[col.key]" size="small" type="date" value-format="YYYY-MM-DD" style="width: 100%" @change="save(row, col.key)" />
            <el-input v-else v-model="row[col.key]" size="small" @change="save(row, col.key)" />
          </template>
        </el-table-column>
        <el-table-column v-if="isCustomers" label="抽出的证据" min-width="252" fixed="right">
          <template #header>抽出的证据 <HelpTip label="证据与抽取">标签显示本次拜访命中的维度和等级。悬停查看具体含义，点击查看原话和留档。尚未抽取时可点「补抽」。</HelpTip></template>
          <template #default="{ row }">
            <el-tag v-if="row.is_simulated" size="small" type="warning" effect="plain">模拟</el-tag>
            <el-tag v-if="row.work_item_id" size="small" effect="plain">行动反馈 #{{ row.work_item_id }}</el-tag>
            <span v-if="row.extract_state === 'running'" class="muted"><el-icon class="is-loading"><Loading /></el-icon> AI 抽取中…</span>
            <template v-else-if="row.extract_state !== 'done'">
              <span class="pending">{{ row.extract_state_text }}</span>
              <el-button text type="primary" size="small" @click="retry(row)">补抽</el-button>
              <div v-if="row.extract_error" class="muted small">{{ row.extract_error }}</div>
            </template>
            <el-popover v-if="row.extract_state === 'done' || row.evidence?.length" placement="left" :width="460" trigger="click">
              <template #reference>
                <button type="button" class="extracted" :aria-label="`${row.id} 查看证据 ${row.extracted || '留档'}`">
                  <span v-for="tag in row.dimTags" :key="tag.code + tag.value" class="dim-tag"
                        :data-dim="tag.code" :class="{ negative: tag.value < 0 }" :title="tag.title">
                    {{ tag.name }}（{{ tag.value }}级）
                  </span>
                  <span v-if="!row.dimTags?.length">{{ row.extracted || '查看证据留档' }}</span>
                </button>
              </template>
              <div class="ev-title">记录 #{{ row.visit_id }} 抽出的证据</div>
              <div v-if="!row.evidence?.length" class="muted">没有抽出任何说法</div>
              <div v-for="e in row.evidence || []" :key="e.id" class="ev-item">
                <div><b>{{ e.level_label }}</b><span v-if="e.scope_label" class="muted"> · {{ e.scope_label }}</span>
                  <el-tag v-if="e.origin === 'manual'" size="small">手动抽取</el-tag>
                  <el-tag size="small" :type="evidenceStatus(e, store.status?.decision_date) === '算数' ? 'success' : 'info'" style="margin-left: 6px">{{ evidenceStatus(e, store.status?.decision_date) }}</el-tag></div>
                <div class="quote">「{{ e.quote || '（没有可用原话）' }}」<span class="muted">{{ e.source_grade }} {{ e.speaker_role || e.speaker || '说话人原文未写明' }}</span></div>
                <div v-for="check in e.checks" :key="check" class="muted small">{{ check }}</div>
                <div v-if="e.status_note" class="muted small">{{ e.status_note }}</div>
              </div>
              <el-button text type="primary" size="small" @click="$router.push({ path: '/evidence', query: { customer: row.id } })">去证据台账看 {{ row.id }} 的全部原话 →</el-button>
            </el-popover>
          </template>
        </el-table-column>
        <el-table-column label="操作" :width="isCustomers ? 178 : 70" fixed="right" class-name="ops">
          <template #default="{ row }">
            <el-button v-if="isCustomers" link type="primary" size="small" @click="manualId = row.visit_id">手动抽取</el-button>
            <el-button v-if="tab === 'segments'" text type="danger" size="small" @click="del(row)">删除</el-button>
            <el-popconfirm v-else :title="deleteText(row)" width="280" @confirm="del(row)"><template #reference><el-button text type="danger" size="small">{{ isCustomers ? '删行' : '删除' }}</el-button></template></el-popconfirm>
            <el-popconfirm v-if="isCustomers" :title="`删除客户 ${row.id} 和它的全部 ${row.rows_of_customer} 行？${CUSTOMER_DELETE_NOTE}`" width="300" @confirm="delCustomer(row)">
              <template #reference><el-button text type="danger" size="small">删客户</el-button></template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <ManualExtraction v-if="manualId !== null" :visit-id="manualId" @close="manualId = null" @saved="manualSaved" />

    <el-dialog v-model="resetOpen" title="重置演示数据" width="min(560px, 96vw)" :close-on-click-modal="!resetting" :show-close="!resetting">
      <el-alert type="warning" :closable="false" show-icon title="重置后回到样例刚装好时的样子，演示中做过的改动都会清掉。" style="margin-bottom: 12px" />
      <div class="reset-block">
        <b>会清空</b>
        <ul>
          <li>导入的、模拟反馈生成的、手工新增的拜访记录，以及从这些拜访抽出的证据</li>
          <li>全部方案分析记录和资源账（已投入的预算、人天、场次）</li>
          <li>行动清单：方案下发的行动、反馈、模拟批次（含正在生成的），核实任务里后来派生或手工加的任务</li>
          <li>客群权重的修改和修改记录</li>
          <li>AI 助手对话记录、AI 调用日志</li>
        </ul>
      </div>
      <div class="reset-block">
        <b>恢复成样例原样</b>
        <ul>
          <li>客户明细：样例的 19 条拜访，加三轮演示补充的 4 条 11–12 月拜访，证据按样例回放（不调用 AI，马上完成）</li>
          <li>客户信号、资源动作、资源上限：样例初始值</li>
          <li>客群权重：全部 1.0；行动清单：样例初始的核实任务</li>
          <li>分析日期：默认仍是演示回放日 2026-11-18</li>
        </ul>
      </div>
      <div class="reset-block">
        <b>不动</b>
        <ul><li>客户分级规则文件 rules.yaml</li></ul>
      </div>
      <div class="muted">放心：重置前会自动把当前数据整库备份到 backend/data/backups/，需要时可以找回。</div>
      <template #footer>
        <el-button :disabled="resetting" @click="resetOpen = false">取消</el-button>
        <el-button type="danger" :loading="resetting" @click="resetDemo">备份并重置</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="addOpen" :title="isCustomers ? '新增一行（记一次拜访）' : `新增${cur.label}`" width="min(560px, 96vw)">
      <template #header="{ titleId }"><div :id="titleId" class="el-dialog__title">
        {{ isCustomers ? '新增一行（记一次拜访）' : `新增${cur.label}` }}
        <HelpTip v-if="isCustomers" label="新增拜访">        填已有的客户ID，就是给这家客户记一次拜访；填新的客户ID，就是新增客户和它的第一次拜访。保存后 AI 按「已知信号」自动抽取证据。</HelpTip>
      </div></template>
      <el-form label-width="150px" size="small">
        <el-form-item v-for="col in cur.cols" :key="col.key" :label="col.label">
          <template v-if="col.tip" #label>{{ col.label }}<HelpTip :label="col.label">{{ col.tip }}</HelpTip></template>
          <el-switch v-if="col.type === 'bool'" v-model="draft[col.key]" />
          <el-input-number v-else-if="col.type === 'num'" v-model="draft[col.key]" :min="0" :step="col.step || 1" :precision="col.precision ?? 0" :value-on-clear="null" />
          <el-select v-else-if="col.type === 'select'" v-model="draft[col.key]" :clearable="col.clearable" :filterable="col.create" :allow-create="col.create"><el-option v-for="o in col.options()" :key="o.value" :label="o.label" :value="o.value" /></el-select>
          <el-date-picker v-else-if="col.type === 'date'" v-model="draft[col.key]" type="date" value-format="YYYY-MM-DD" />
          <el-autocomplete v-else-if="isCustomers && col.key === 'id'" v-model="draft.id" :fetch-suggestions="suggestCustomers" placeholder="如 C01，或新的客户ID" @select="(c: any) => fillCustomer(c.value)" @change="fillCustomer(draft.id)" />
          <el-input v-else v-model="draft[col.key]" :type="col.key === 'known_signal' ? 'textarea' : 'text'" :rows="3" />
        </el-form-item>
      </el-form>
      <template #footer><el-button @click="addOpen = false">取消</el-button><el-button type="primary" @click="create">保存</el-button></template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Loading } from '@element-plus/icons-vue'
import { useRoute } from 'vue-router'
import { api } from '../api'
import { bump, loadRefs, store } from '../store'
import { DIMS, SOURCE_TYPES } from '../labels'
import { evidenceStatus } from '../evidenceStatus'
import ManualExtraction from '../components/ManualExtraction.vue'
import HelpTip from '../components/HelpTip.vue'

const route = useRoute()
const segOpts = () => store.segments.map((s) => ({ value: s.id, label: `${s.id} ${s.name}` }))
const sourceOpts = () => SOURCE_TYPES.filter((s) => s !== '其他').map((s) => ({ value: s, label: s }))
type Col = { key: string; label: string; tip?: string; type?: string; width?: number; minWidth?: number; step?: number; precision?: number; options?: any; clearable?: boolean; create?: boolean }
const CUSTOMER_DELETE_NOTE = '它的全部证据作废留档（写明「客户已删除」），核实任务关闭留档。'
const tables: { key: string; label: string; hint: string; cols: Col[]; blank: any }[] = [
  {
    key: 'limits', label: '资源上限', hint: '方案分析每一轮的资源都是独立的硬上限：首轮（编号 FIRST）这一行是「方案分析」默认带入的本轮资源，可以在分析时改；方案一生成就计入投入，没有预留、锁定或到期退回。整体（编号 ALL）这一行只作参考，用来在复盘时估算还能追加多少，不做 90 天累计校验。',
    cols: [
      { key: 'id', label: '编号', width: 80 }, { key: 'name', label: '名称', minWidth: 120 },
      { key: 'days', label: '天数', type: 'num', width: 110, tip: '首轮这一行是方案分析默认的阶段天数' },
      { key: 'budget_wan', label: '预算（万元）', type: 'num', step: 1, precision: 1, tip: '这一轮最多花多少钱（方案分析默认带入，必须填）' },
      { key: 'person_days_cap', label: '人天上限', type: 'num', tip: '这一轮最多投入多少人天' },
      { key: 'event_cap', label: '活动最多几场', type: 'num', tip: '这一轮演示、工作坊、说明会等客户活动的总场数' },
      { key: 'deep_cap', label: '深度评估/培训最多几次', type: 'num', tip: '这一轮深度评估和培训共用的名额' },
    ],
    blank: { id: '', name: '', days: 30 },
  },
  {
    key: 'segments', label: '客户信号', hint: '客户分成几类，每个动作和每家客户都归到一类；第 30 天按客群判加码还是止损。改这里会让这个客群的客户重新抽取证据。',
    cols: [{ key: 'id', label: '编号', width: 80 }, { key: 'name', label: '名称', width: 140 },
      { key: 'known_signal', label: '已知信号', minWidth: 240, tip: '这类客户的整体情况，抽取时作为背景交给 AI 帮它理解；证据只能引用客户自己的原话' },
      { key: 'to_verify', label: '仍需验证', minWidth: 240, tip: '这类客户还要验证什么，同样只作背景' }],
    blank: { id: '', name: '', known_signal: '', to_verify: '' },
  },
  {
    key: 'actions', label: '资源动作', hint: '这里只管成本和次数。动作只给总部做还是只给门店做、要先做完哪个动作，都写在客户分级规则（rules.yaml）的过关条件里。',
    cols: [
      { key: 'id', label: '编号', width: 64 }, { key: 'name', label: '名称', minWidth: 120 },
      { key: 'segment_id', label: '客群', type: 'select', options: segOpts, width: 130, tip: '这个动作只排给这一类客户' },
      { key: 'category', label: '类别', type: 'select', options: () => [{ value: 'EVENT', label: '客户活动' }, { value: 'DEEP', label: '深度评估/培训' }], width: 130, tip: '决定它占「活动场次」还是「深度评估/培训」的名额' },
      { key: 'unit_cost_wan', label: '做一次要花的钱（万元）', type: 'num', step: 0.1, precision: 1, width: 120, tip: '每排一次扣多少预算' },
      { key: 'unit_person_days', label: '做一次要花的人天', type: 'num', width: 110, tip: '每排一次扣多少人天' },
      { key: 'count_cap', label: '最多做几次', type: 'num', width: 110, tip: '这个动作每一轮最多排几次（每轮独立，不跨轮累计）；留空 = 不限' },
      { key: 'enabled', label: '启用', type: 'bool', width: 60, tip: '关掉后算方案时完全不考虑这个动作' },
    ],
    blank: { id: '', name: '', segment_id: '', category: 'EVENT', unit_cost_wan: 1, unit_person_days: 1, count_cap: null, enabled: true },
  },
  {
    key: 'customers', label: '客户明细', hint: '一行就是一次拜访，同一家客户可以有多行。保存后 AI 从「已知信号」里摘出原句、判成八个维度；改已知信号、证据来源或最近接触会作废这一行的证据再重抽，旧证据留档。客群、城市、名称、排除按客户统一，改一行这家客户的所有行一起改。',
    cols: [
      { key: 'id', label: '客户ID', width: 76 }, { key: 'name', label: '名称', minWidth: 130, tip: '题目只给编号，名称是为了好读补的' },
      { key: 'segment_id', label: '客群编号', type: 'select', options: segOpts, width: 130, tip: '决定这家客户能排哪些动作' }, { key: 'city', label: '城市', width: 100 },
      { key: 'last_contact', label: '最近接触', type: 'date', width: 140, tip: '这次拜访的日期，抽出的证据按这天记' },
      { key: 'known_signal', label: '已知信号', minWidth: 200, tip: '这次拜访记下的情况，AI 只从这里摘原话' },
      { key: 'source', label: '证据来源', type: 'select', options: sourceOpts, create: true, width: 120, tip: '按分级规则配置判一手还是转述。默认访谈记录、会议纪要、电话纪要、电话为一手口头，邮件、门店回复为一手书面，其他来源按转述处理' },
      { key: 'status', label: '当前状态', width: 110, tip: '只供对照，不当证据；客户分级显示最近一次拜访的' }, { key: 'pending_item', label: '待核事项', minWidth: 180, tip: '只用最近一次拜访的那一行派核实问题，不改变等级' },
      { key: 'note', label: '备注', minWidth: 140 }, { key: 'excluded', label: '排除', type: 'bool', width: 60, tip: '打开后这家客户不参与任何方案' },
    ],
    blank: { id: '', name: '', segment_id: '', city: '', last_contact: '', known_signal: '', source: '访谈记录', status: '', pending_item: '', note: '', excluded: false },
  },
]
const tab = ref(String(route.query.tab || 'limits'))
const cur = computed(() => tables.find((t) => t.key === tab.value) || tables[0])
const isCustomers = computed(() => tab.value === 'customers')
const listUrl = computed(() => {
  if (isCustomers.value) return '/api/data/visits'
  if (tab.value === 'segments') return '/api/data/segments?signals_only=true'
  return `/api/data/${tab.value}`
})
const rows = ref<any[]>([])
const manualId = ref<number | null>(null)
let timer: number | undefined
let loadNumber = 0

type VisitEvidence = {
  kind: string; dimension: string; value: number; status: string; level_label: string; scope_label: string
}

// 按台账的维度顺序展示。同一维度同一级只显示一次，提示中保留各个动作或预算周期。
function dimensionTags(evidence: VisitEvidence[]) {
  return DIMS.flatMap(({ code, name }) => {
    const levels = new Map<number, Set<string>>()
    for (const e of evidence) {
      if (e.kind !== 'dim' || e.dimension !== code || !e.value || e.status === 'WITHDRAWN') continue
      const details = levels.get(e.value) ?? new Set<string>()
      details.add([e.level_label, e.scope_label].filter(Boolean).join(' · '))
      levels.set(e.value, details)
    }
    return Array.from(levels, ([value, details]) => ({ code, name, value, title: [...details].join('\n') }))
  })
}

async function load() {
  const url = listUrl.value
  const current = ++loadNumber
  const result = await api.get(url)
  if (url !== listUrl.value || current !== loadNumber) return
  rows.value = isCustomers.value
    ? result.map((row: any) => ({ ...row, dimTags: row.extract_state === 'done' ? dimensionTags(row.evidence) : [] }))
    : result
  poll()
}
async function manualSaved() {
  bump()
  await load()
}
function poll() {
  window.clearTimeout(timer)
  if (isCustomers.value && rows.value.some((r) => r.extract_state === 'running')) {
    timer = window.setTimeout(async () => {
      const before = rows.value.filter((r) => r.extract_state === 'running').length
      await load()
      if (rows.value.filter((r) => r.extract_state === 'running').length < before) bump()
    }, 2500)
  }
}
// 换标签时先清空旧表的行：否则新表的列（如客户明细的证据列）会拿旧行去渲染而报错
watch(tab, () => { rows.value = []; load() })
watch(() => route.query.tab, (v) => { if (v) tab.value = String(v) })

const UNIFIED = ['name', 'segment_id', 'city', 'excluded']
const REEXTRACT = ['known_signal', 'source', 'last_contact']
async function confirmSegment(id: string, verb: string) {
  const impact = await api.get(`/api/data/segments/${id}/impact`)
  return confirmSignalChange(`${verb}会让这个客群的 ${impact.customers} 家客户重新抽取（${impact.visits} 行拜访记录）。`)
}
function confirmSignalChange(message: string) {
  return ElMessageBox.confirm(`${message} 旧证据作废留档，再按更新后的背景重抽。确定保存？`, '客户信号改动', { type: 'warning' })
    .then(() => true).catch(() => false)
}
async function save(row: any, key: string) {
  if (isCustomers.value) {
    const result = await api.put(`/api/data/visits/${row.visit_id}`, { [key]: row[key] })
    if (result.extracting && REEXTRACT.includes(key)) ElMessage.info('这一行的旧证据已作废留档，AI 正在按新内容重抽')
    else if (UNIFIED.includes(key) && row.rows_of_customer > 1) ElMessage.info(`已同步到 ${row.id} 的全部 ${row.rows_of_customer} 行`)
    await load()
  } else {
    if (tab.value === 'segments' && !(await confirmSegment(row.id, '改这条客户信号'))) return load()
    await api.put(`/api/data/${tab.value}/${row.id}`, { [key]: row[key] })
    if (tab.value === 'segments') await load()
  }
  await loadRefs()
  bump()
}
function deleteText(row: any) {
  if (!isCustomers.value) return '删除这一行？'
  if (row.work_item_id && rows.value.filter(r => r.work_item_id === row.work_item_id).length === 1)
    return '删除这次拜访并撤回证据？这是最后一条反馈，未关闭的行动将回到待办或逾期。'
  if (row.rows_of_customer <= 1) return `这是 ${row.id} 的最后一行，删掉就是删除这家客户：${CUSTOMER_DELETE_NOTE}`
  return '删除这次拜访？这一行抽出的证据作废留档，其他行不动。'
}
async function del(row: any) {
  if (isCustomers.value) await api.del(`/api/data/visits/${row.visit_id}`)
  else {
    if (tab.value === 'segments' && !(await confirmSegment(row.id, '删除这条客户信号'))) return
    await api.del(`/api/data/${tab.value}/${row.id}`)
  }
  await load()
  await loadRefs()
  bump()
}
async function delCustomer(row: any) {
  await api.del(`/api/data/customers/${row.id}`)
  await load()
  await loadRefs()
  bump()
}
async function retry(row: any) {
  await api.post(`/api/data/visits/${row.visit_id}/extract`)
  await load()
}
const addOpen = ref(false)
const draft = reactive<any>({})
function openAdd() {
  Object.keys(draft).forEach((k) => delete draft[k])
  Object.assign(draft, JSON.parse(JSON.stringify(cur.value.blank)))
  if (isCustomers.value) draft.last_contact = store.status?.decision_date || ''
  addOpen.value = true
}
function suggestCustomers(q: string, cb: (items: any[]) => void) {
  cb(store.customers.filter((c) => !q || c.id.includes(q.toUpperCase()) || c.name.includes(q)).map((c) => ({ value: c.id, label: c.name })))
}
function fillCustomer(id: string) {
  const c = store.customers.find((x) => x.id === id)
  if (c) UNIFIED.forEach((k) => { draft[k] = c[k] })
}
async function create() {
  if (!draft.id) return ElMessage.warning(isCustomers.value ? '请填写客户ID' : '请填写编号')
  if (isCustomers.value) {
    await api.post('/api/data/visits', draft)
    ElMessage.success('已保存，AI 正在抽取这次拜访的证据')
  } else {
    if (tab.value === 'segments' && !(await confirmSegment(draft.id, '新增这条客户信号'))) return
    await api.post(`/api/data/${tab.value}`, draft)
  }
  addOpen.value = false
  await load()
  await loadRefs()
  bump()
}
async function doImport(opt: any) {
  const fd = new FormData()
  fd.append('file', opt.file)
  const url = `/api/data/import/${tab.value}`
  if (tab.value === 'segments') {
    const { impacts } = await api.post(`${url}?preview=true`, fd)
    if (impacts.length) {
      const details = impacts.map((i: any) => `${i.segment_id} 的 ${i.customers} 家客户（${i.visits} 行拜访记录）`).join('、')
      if (!(await confirmSignalChange(`导入会让客群 ${details}重新抽取。`))) return
    }
  }
  const r = await api.post(url, fd)
  ElMessage.success(`导入 ${r.imported} 行`)
  await load()
  await loadRefs()
  bump()
}
const resetOpen = ref(false)
const resetting = ref(false)
async function resetDemo() {
  resetting.value = true
  try {
    const r = await api.post('/api/sample-data/reset')
    localStorage.removeItem('lc-assistant-history')
    resetOpen.value = false
    ElMessage({ type: 'success', duration: 8000, showClose: true,
      message: `已重置为演示初始数据（${r.visits} 条拜访）。重置前的数据已备份为 ${r.backup_dir}/${r.backup}` })
    await load()
    await loadRefs()
    bump()
  } finally {
    resetting.value = false
  }
}
onMounted(async () => {
  await loadRefs()
  await load()
})
onBeforeUnmount(() => window.clearTimeout(timer))
</script>

<style scoped>
.title-bar { margin-bottom: 4px; }
.title-bar .page-title { margin: 0; }
.reset-block { margin-bottom: 10px; line-height: 1.7; }
.reset-block ul { margin: 2px 0 0; padding-left: 20px; }
.pending { color: #b26a00; }
:deep(.ops .cell) { display: flex; align-items: center; gap: 6px; white-space: nowrap; }
:deep(.ops .el-button) { margin: 0; padding: 4px; }
.small { font-size: 12px; line-height: 1.5; }
.extracted {
  display: flex; flex-wrap: wrap; gap: 4px; padding: 0; border: 0; background: none;
  color: var(--lc-primary); font: inherit; text-align: left; cursor: pointer;
}
.extracted:focus-visible { outline: 2px solid var(--lc-primary); outline-offset: 2px; }
.dim-tag {
  padding: 1px 3px 1px 7px; border-radius: 5px; font-size: 12px; font-weight: 500;
  line-height: 20px; white-space: nowrap;
}
.dim-tag:hover { box-shadow: inset 0 0 0 1px currentColor; }
.dim-tag[data-dim="N"] { color: #1855a5; background: #e7f1ff; }
.dim-tag[data-dim="K"] { color: #6841a5; background: #f1ebff; }
.dim-tag[data-dim="M"] { color: #086957; background: #dff5ed; }
.dim-tag[data-dim="P"] { color: #854c09; background: #fff1d9; }
.dim-tag[data-dim="A"] { color: #943d71; background: #fceaf5; }
.dim-tag[data-dim="B"] { color: #38621e; background: #eaf5dd; }
.dim-tag[data-dim="D"] { color: #11657e; background: #def4fb; }
.dim-tag[data-dim="C"] { color: #485882; background: #e9edfc; }
.dim-tag.negative { color: #aa2930; background: #ffe8e7; }
.ev-title { font-weight: 600; margin-bottom: 8px; color: #355471; }
.ev-item { border-top: 1px solid #eef2f7; padding: 6px 0; }
.quote { margin: 2px 0; }
</style>
