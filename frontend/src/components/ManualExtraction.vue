<template>
  <el-dialog v-model="open" title="手动抽取" width="min(940px, 96vw)" top="4vh" class="manual-editor"
    :close-on-click-modal="false" :close-on-press-escape="!saving" :show-close="!saving" @closed="emit('close')">
    <template #header="{ titleId }">
      <div :id="titleId" class="heading">
        <b>手动抽取</b>
        <HelpTip label="手动抽取">只修订本次拜访。依据须逐字摘自原文，保存后按来源、时效和其他拜访证据合并分级。旧证据在台账留档。</HelpTip>
        <span v-if="doc">{{ doc.customer_id }} {{ doc.name }}　·　{{ doc.last_contact || '日期未填' }}</span>
        <span class="muted">拜访 #{{ visitId }}</span>
      </div>
    </template>
    <div v-if="doc" class="editor-body">
      <div class="source">
        <div class="source-label">本次拜访原文　{{ doc.source || '来源未填' }} · {{ doc.grade }}</div>
        <div class="original">{{ doc.known_signal || '未填写已知信号' }}</div>
      </div>
      <div v-if="incomplete" class="warning">请先回到客户明细，补全最近接触日期、证据来源和已知信号。</div>
      <div v-else-if="doc.extract_state === 'running'" class="warning">AI 正在抽取。手动保存后，本轮 AI 结果不会再写入。</div>
      <div class="list">
        <div class="line header">
          <span>维度</span>
          <span>等级与含义 <HelpTip label="填写等级">选好等级后填写原话和相关要素。选 0 级可清除原判定。动作、预算范围和受限动作可分别加一条。</HelpTip></span>
          <span>依据 · 连续原话</span><span>来源</span><span>操作</span>
        </div>
        <section v-for="(row, index) in rows" :key="row.key" :class="{ changed: changed(row), removed: row.remove }">
          <div class="line">
            <strong>{{ row.spec.name }}</strong>
            <el-select v-model="row.edit.value" size="small" placeholder="未抽取" :aria-label="row.spec.name + '等级'"
              :disabled="saving || row.remove" @change="selectLevel(row)">
              <el-option v-for="level in row.spec.levels" :key="level.value" :value="level.value"
                :label="`${level.value} 级 · ${level.label}${level.value === 0 && row.before ? '（清除）' : ''}`" />
            </el-select>
            <div class="basis">
              <span v-if="row.remove">保存后撤回这条证据</span>
              <template v-else-if="row.edit.value || row.before">
                <el-input v-model="row.edit.quote" type="textarea" :autosize="{ minRows: 1, maxRows: 3 }" resize="none"
                  :aria-label="row.spec.name + '依据'" :disabled="saving" placeholder="摘录连续原话" />
                <el-button v-if="!row.edit.quote" link size="small" type="primary" :disabled="saving"
                  @click="row.edit.quote = doc.known_signal">引用全文</el-button>
              </template>
              <span v-else class="muted">—</span>
            </div>
            <span class="origin" :class="{ edited: changed(row) }">{{ row.remove ? '待清除' : changed(row) ? '待保存' : row.origin || '—' }}</span>
            <div class="operations">
              <el-button v-if="!row.remove && (row.edit.value || row.before)" link size="small" type="primary"
                @click="row.expanded = !row.expanded">{{ row.expanded ? '收起' : '详情' }}</el-button>
              <el-button v-if="row.edit.value || row.before || row.extra" link size="small"
                :type="row.remove ? 'primary' : 'danger'" :disabled="saving" @click="clear(row, index)">{{ row.remove ? '恢复' : '清除' }}</el-button>
              <el-button v-if="['M','B','C'].includes(row.spec.id) && !row.remove && (row.before || row.edit.value)"
                link size="small" type="primary" :disabled="saving" @click="add(row, index)">+ 一条</el-button>
            </div>
          </div>
          <div v-if="row.before && !row.remove && (row.scope || row.status !== '算数')" class="meta">
            原记录 {{ row.scope }} · {{ row.status }}
          </div>
          <div v-if="row.expanded && !row.remove" class="details">
            <label v-if="row.spec.id === 'M'">关联动作
              <el-select v-model="row.edit.action" size="small" placeholder="选择原文中的动作" :disabled="saving">
                <el-option v-for="(code, label) in doc.actions" :key="label" :value="label"
                  :label="label === code ? label : label + ' · ' + code" />
              </el-select>
            </label>
            <label v-for="(name, key) in fields(row)" :key="key">{{ name }}
              <el-select v-if="key === 'restricted_action'" v-model="row.edit.elements[key]" size="small" :disabled="saving">
                <el-option v-for="(text, code) in doc.catalog" :key="code" :value="code" :label="code + ' ' + text" />
              </el-select>
              <el-input v-else v-model="row.edit.elements[key]" size="small" :disabled="saving"
                :placeholder="row.spec.id === 'P' && row.edit.value === 1 ? '两项至少填一项' : '从引文中摘录'" />
            </label>
            <label v-if="row.spec.id === 'A' && row.edit.value >= 2 && doc.members.length">覆盖门店
              <el-select v-model="row.edit.covers" multiple size="small" :disabled="saving" placeholder="仅选原文明示的门店">
                <el-option v-for="id in doc.members" :key="id" :value="id" :label="custName(id)" />
              </el-select>
            </label>
            <label>说话人职务
              <el-select v-model="row.edit.role" clearable filterable allow-create size="small" placeholder="原文未写可留空" :disabled="saving">
                <el-option v-for="role in doc.roles.filter(r => doc?.known_signal.includes(r))" :key="role" :value="role" />
              </el-select>
            </label>
            <label>说话人
              <el-input v-model="row.edit.speaker" size="small" :disabled="saving" placeholder="原文未写可留空" />
            </label>
            <label>事实日期
              <el-date-picker v-model="row.edit.fact_date" type="date" value-format="YYYY-MM-DD" size="small"
                :disabled="saving" :clearable="false" style="width: 100%" />
            </label>
            <div class="flags">
              <el-checkbox v-model="row.edit.reported" :disabled="saving" size="small">原话是转述</el-checkbox>
              <el-checkbox v-model="row.edit.corrects" :disabled="saving" size="small">原文明确更正</el-checkbox>
            </div>
            <div v-if="row.spec.id === 'K' || row.spec.id === 'M' && row.edit.value === 2" class="help">
              判定要素 <HelpTip :label="row.spec.name">
                {{ row.spec.id === 'K' ? '请填写原文职务，或引用含“引荐”“联系人”的原话。' : '引文需包含明确同意、对接人和唯一的约定日期。' }}
              </HelpTip>
            </div>
          </div>
        </section>
      </div>
    </div>
    <el-skeleton v-else-if="!error" :rows="6" animated />
    <template #footer>
      <div class="foot">
        <div v-if="error" role="alert" class="error">{{ error }}</div>
        <span v-else>将保存 {{ edits.length }} 条，清除 {{ removed.length }} 条</span>
        <el-button :disabled="saving" @click="open = false">取消</el-button>
        <el-button type="primary" :loading="saving" :disabled="!doc || (!edits.length && !removed.length)" @click="save">保存</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'
import { custName, store } from '../store'
import { evidenceStatus } from '../evidenceStatus'
import HelpTip from './HelpTip.vue'

type Level = { value: number; label: string; fields: Record<string, string> }
type Dimension = { id: string; name: string; levels: Level[] }
type Edit = {
  id: number | null; dimension: string; value: number; quote: string; action: string
  elements: Record<string, string>; role: string; speaker: string; fact_date: string
  reported: boolean; covers: string[]; corrects: boolean
}
type Entry = { edit: Edit; scope: string; status: string; origin: string; valid_until: string | null }
type Editor = {
  visit_id: number; customer_id: string; name: string; revision: string; extract_state: string
  last_contact: string; known_signal: string; source: string; grade: string; roles: string[]
  dimensions: Dimension[]; entries: Entry[]; actions: Record<string, string>; catalog: Record<string, string>; members: string[]
}
type Row = {
  key: number; spec: Dimension; edit: Edit; before?: Edit; scope?: string; status?: string
  origin?: string; expanded: boolean; extra: boolean; remove: boolean
}

const props = defineProps<{ visitId: number }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const url = `/api/data/visits/${props.visitId}/manual`
const open = ref(true)
const doc = ref<Editor>()
const saving = ref(false)
const error = ref('')
const rows = ref<Row[]>([])
const incomplete = computed(() => !doc.value?.last_contact || !doc.value.known_signal.trim() || !doc.value.source.trim())
let nextKey = 0

function makeRow(spec: Dimension, entry?: Entry, extra = false): Row {
  const edit = entry ? structuredClone(entry.edit) : {
    id: null, dimension: spec.id, value: 0, quote: '', action: '', role: '', speaker: '',
    fact_date: doc.value!.last_contact, elements: {}, reported: false, covers: [], corrects: false,
  }
  const status = entry && evidenceStatus({ ...edit, ...entry }, store.status?.decision_date)
  const origin = entry && ({ manual: '人工', llm: 'AI', fixture: '回放样本' }[entry.origin] || '已有')
  return { key: ++nextKey, spec, edit, before: entry?.edit, scope: entry?.scope, status, origin,
    expanded: false, extra, remove: false }
}

onMounted(async () => {
  try {
    const data = await api.get<Editor>(url)
    if (data.visit_id !== props.visitId) throw new Error('拜访记录不匹配，请重新打开')
    doc.value = data
    rows.value = data.dimensions.flatMap(spec => {
      const entries = data.entries.filter(e => e.edit.dimension === spec.id)
      return entries.length ? entries.map(e => makeRow(spec, e)) : [makeRow(spec)]
    })
  } catch (e) {
    error.value = e instanceof Error ? e.message : '读取失败，请重新打开'
  }
})

function fields(row: Row): Record<string, string> {
  return row.spec.levels.find(l => l.value === row.edit.value)?.fields || {}
}
function selectLevel(row: Row) {
  error.value = ''
  row.remove = !!row.before && !row.edit.value
  row.expanded = !!row.edit.value
}
function clear(row: Row, index: number) {
  error.value = ''
  if (row.before) {
    row.remove = !row.remove
    if (!row.remove) row.edit = JSON.parse(JSON.stringify(row.before))
  } else if (row.extra) rows.value.splice(index, 1)
  else rows.value[index] = makeRow(row.spec)
}
function add(row: Row, index: number) {
  rows.value.splice(index + 1, 0, makeRow(row.spec, undefined, true))
}

function payload(row: Row): Edit {
  const edit = row.edit
  const elements = Object.fromEntries(Object.keys(fields(row)).filter(k => edit.elements[k]?.trim()).map(k => [k, edit.elements[k].trim()]))
  return { ...edit, quote: edit.quote.trim(), elements, role: edit.role || '', covers: edit.value >= 2 ? edit.covers : [] }
}
function changed(row: Row) {
  return row.remove || (row.before ? JSON.stringify(payload(row)) !== JSON.stringify(row.before) : !!row.edit.value)
}
const edits = computed(() => rows.value.filter(r => !r.remove && changed(r)))
const removed = computed(() => rows.value.filter(r => r.remove))

function validate(row: Row, data: Editor) {
  const e = payload(row)
  if (!row.spec.levels.some(l => l.value === e.value) || !e.value) return '请选择有效等级'
  if (!e.quote || !data.known_signal.includes(e.quote)) return '依据须摘自本次拜访原文中的连续文字'
  if (e.dimension === 'M' && !Object.hasOwn(data.actions, e.action)) return '请选择适用于本客户的关联动作'
  if (e.dimension === 'P' && e.value === 1) {
    if (!e.elements.dept && !e.elements.approver) return '请填写归口部门或审批人'
  } else {
    for (const [key, label] of Object.entries(fields(row))) {
      if (!e.elements[key]) return '请填写' + label
    }
  }
  if (!data.known_signal.includes(e.role || '') || !data.known_signal.includes(e.speaker)) return '说话人和职务需出现在原文中'
  if (e.covers.some(id => !data.members.includes(id))) return '覆盖门店不属于本客户'
  if (!e.fact_date || e.fact_date > data.last_contact) return '事实日期不能晚于拜访日期'
}

async function save() {
  if (!doc.value || saving.value) return
  const data = doc.value
  if (incomplete.value && edits.value.length) {
    error.value = '请先补全拜访日期、原文和来源'
    return
  }
  for (const row of edits.value) {
    const problem = validate(row, data)
    if (problem) {
      error.value = row.spec.name + ' · ' + problem
      row.expanded = true
      return
    }
  }
  error.value = ''
  saving.value = true
  try {
    await api.put(url, { revision: data.revision, changes: edits.value.map(payload), remove_ids: removed.value.map(r => r.edit.id) })
    ElMessage.success('手动抽取已保存，客户分级和核实任务已更新')
    open.value = false
    emit('saved')
  } catch (e) {
    error.value = e instanceof Error && !(e instanceof TypeError) ? e.message : '连接失败，草稿已保留，请检查服务后重试'
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.heading, .foot, .operations, .basis { display: flex; align-items: center; gap: 10px; }
.heading { flex-wrap: wrap; padding-right: 16px; }
.heading b { font-size: 18px; color: #193c61; }
.heading span { font-size: 13px; }
.editor-body { display: flex; flex-direction: column; max-height: calc(92vh - 136px); font-size: 13px; }
.source { padding: 10px 14px; border-radius: 6px; background: #f2f7fd; }
.source-label { font-size: 12px; color: #526b8c; }
.original { color: #18395d; margin-top: 5px; line-height: 1.6; max-height: 13vh; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
.source { margin-bottom: 8px; }
.warning { font-size: 12px; margin: 0 0 8px; }
.warning { color: #a96000; }
.list { overflow: auto; border: 1px solid #e3eaf2; border-radius: 5px; }
.line { display: grid; grid-template-columns: 90px minmax(200px, 1fr) minmax(192px, 1.15fr) 55px 122px; gap: 10px; align-items: center; padding: 8px 12px; min-width: 740px; }
.header { position: sticky; top: 0; z-index: 2; background: #f5f7fa; color: #526b8c; font-size: 12px; }
section { border-top: 1px solid #e7edf4; min-width: 740px; }
strong { color: #355471; font-weight: 600; }
.basis, .operations { gap: 7px; font-size: 12px; }
.basis :deep(textarea) { font-size: 12px; line-height: 16px; padding: 5px 8px; }
.operations .el-button, .foot .el-button { margin: 0; }
.origin, .meta, .help { color: #65788f; font-size: 12px; }
.meta { margin: -3px 0 8px 112px; }
.changed { background: #f5faff; }
.edited { color: #1f6feb; }
.removed { background: #fff6f6; }
.removed .origin, .removed .basis, .error { color: #c03838; }
.details { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); align-items: end; gap: 8px 14px; padding: 3px 16px 12px 112px; font-size: 12px; }
.details label { display: grid; gap: 4px; }
.flags { grid-column: span 2; }
.help { grid-column: 1 / -1; }
.foot { text-align: left; font-size: 12px; color: #65788f; }
.foot > :first-child { flex: 1; overflow: auto; max-height: 52px; overflow-wrap: anywhere; }
</style>
