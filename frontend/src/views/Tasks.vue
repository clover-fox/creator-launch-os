<template>
  <div class="page">
    <h2 class="page-title with-help">行动清单 <HelpTip label="行动清单">
      这里汇总两类要去做的事：方案分析生效后下发的<b>方案动作</b>，和规则派出的<b>核实任务</b>。
      运营做完后点「反馈」，记一次合作触达并写下达人原话，这条行动就算已反馈。系统随后抽取原话，更新达人等级。
    </HelpTip></h2>

    <div class="kpis">
      <div class="kpi"><span class="kpi-val">{{ counts.open ?? 0 }}</span><span>件没反馈</span></div>
      <div class="kpi warn"><span class="kpi-val">{{ counts.overdue ?? 0 }}</span><span>件已逾期</span></div>
      <div class="kpi ok"><span class="kpi-val">{{ counts.done ?? 0 }}</span><span>件已反馈</span></div>
      <div class="kpi muted-kpi">
        <span>方案动作 {{ counts.by_kind?.plan.open ?? 0 }} 件没反馈 · 核实任务 {{ counts.by_kind?.verify.open ?? 0 }} 件没反馈</span>
      </div>
    </div>

    <el-card>
      <div class="toolbar">
        <span class="label">按哪天看</span>
        <el-date-picker v-model="day" size="small" type="date" value-format="YYYY-MM-DD" style="width: 140px" :clearable="false" @change="load" />
        <HelpTip label="按哪天看">
          状态按这一天算：这天之前（含当天）有反馈就是「已反馈」；没反馈且过了截止日就是「逾期」，其余是「待办」。
          默认取系统时钟、最近拜访日和最近生效分析日中的最晚一天（{{ board?.default_day }}）。未开始的行动不计入。换日期只是换个角度看，不会推进系统时钟。
        </HelpTip>
        <el-radio-group v-model="status" size="small">
          <el-radio-button value="open">没反馈（{{ counts.open ?? 0 }}）</el-radio-button>
          <el-radio-button value="overdue">逾期（{{ counts.overdue ?? 0 }}）</el-radio-button>
          <el-radio-button value="done">已反馈（{{ counts.done ?? 0 }}）</el-radio-button>
          <el-radio-button value="all">全部（含已关闭 {{ counts.closed ?? 0 }}）</el-radio-button>
        </el-radio-group>
        <el-select v-model="kind" size="small" style="width: 120px">
          <el-option value="all" label="两类都看" /><el-option value="plan" label="方案动作" /><el-option value="verify" label="核实任务" />
        </el-select>
        <el-select v-model="customer" size="small" clearable filterable placeholder="全部客户" style="width: 150px">
          <el-option v-for="c in store.customers" :key="c.id" :label="`${c.id} ${c.name}`" :value="c.id" />
        </el-select>
        <span class="spacer" />
        <el-select v-model="simPlan" size="small" placeholder="选一份生效方案" style="width: 210px" clearable>
          <el-option v-for="p in plans" :key="p.id" :value="p.id" :label="`第 ${p.id} 次 · ${p.as_of} · ${p.goal_label}`" />
        </el-select>
        <el-button size="small" type="success" plain :disabled="!simPlan || simBusy" @click="simulate({ analysis_id: simPlan })">按方案生成模拟反馈</el-button>
        <HelpTip label="模拟反馈">演示用：AI 按每条行动写一条客户反馈，和手填的反馈走同一条路，标「模拟」。只给还没反馈的行动生成；已有反馈、已关闭的跳过并列出原因。模型不可用时按规则模板生成。</HelpTip>
        <el-button size="small" @click="previewCleanup(null)">清理模拟反馈</el-button>
        <el-button size="small" @click="addManual">手工加一个问题</el-button>
      </div>
      <el-alert v-if="batch" :type="batch.state === 'failed' ? 'error' : simBusy || !batch.written ? 'info' : 'success'"
        :closable="!simBusy" show-icon style="margin-bottom: 10px" @close="batch = null"
        :title="batch.id ? `模拟反馈批次 #${batch.id}：${batch.state_text}` : batch.state_text">
        <div v-if="batch.total">要生成 {{ batch.total }} 条，已写入 {{ batch.written }} 条<template v-if="batch.generator">（{{ batch.generator === 'ai' ? 'AI 生成' : '按规则模板生成' }}）</template><template v-if="batch.visit_ids?.length">；抽取：已完成 {{ batch.extracted }}、进行中 {{ batch.extracting }}、失败 {{ batch.extract_failed }}</template>。</div>
        <div v-for="s in batch.skipped" :key="s.item_id" class="small">跳过 {{ s.customer_id }} {{ s.action_id }}：{{ s.reason }}</div>
        <el-button v-if="batch.state === 'done' && batch.written" link size="small" type="primary" @click="previewCleanup(batch.id)">撤回这一批</el-button>
      </el-alert>

      <el-table :data="rows" size="small" border row-key="id" empty-text="这个条件下没有行动">
        <el-table-column label="来源" width="150">
          <template #default="{ row }">
            <el-tag size="small" :type="row.kind === 'plan' ? 'primary' : 'warning'" effect="light">{{ row.kind_text }}</el-tag>
            <div class="small">
              <router-link v-if="row.kind === 'plan'" :to="{ path: '/analysis', query: { id: row.source.analysis_id } }">{{ row.source.text }}</router-link>
              <span v-else class="muted">{{ row.source.text }}<span v-if="row.source.star" class="star"> ★</span></span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="客户" width="140">
          <template #default="{ row }">
            <router-link :to="{ path: '/evidence', query: { customer: row.customer_id } }">{{ row.customer_id }} {{ row.customer_name }}</router-link>
          </template>
        </el-table-column>
        <el-table-column label="要做什么" min-width="250">
          <template #default="{ row }">
            <div v-if="row.kind === 'plan'"><b>{{ row.action_id }} {{ row.action_name }}</b></div>
            <div v-if="row.kind === 'plan'" class="small muted">
              顺带问清：{{ row.purpose.slice(0, 32) }}<template v-if="row.purpose.length > 32">…
                <HelpTip label="核实问题">{{ row.purpose }}</HelpTip>
              </template>
            </div>
            <div v-else>{{ row.purpose }}</div>
            <div v-if="row.target_dims.length" class="small muted">要推动：{{ row.target_dims.join('、') }}</div>
            <div v-if="row.conditions.length" class="small warn-text">执行前先核实 {{ row.conditions.length }} 项
              <HelpTip label="执行条件"><div v-for="c in row.conditions" :key="c">{{ c }}</div></HelpTip></div>
          </template>
        </el-table-column>
        <el-table-column label="问谁 · 谁负责" width="120">
          <template #default="{ row }">
            <div v-if="row.ask_role">{{ row.ask_role }}</div>
            <div class="small muted">{{ row.owner || '未指派' }}</div>
          </template>
        </el-table-column>
        <el-table-column width="98">
          <template #header>截止日 <HelpTip label="截止日">方案动作截止到方案时间窗最后一天，核实任务沿用原期限。截止日当天仍可反馈；逾期也能补报，会标「迟报」。逾期不退资源。</HelpTip></template>
          <template #default="{ row }">{{ row.due_date || '不限' }}</template>
        </el-table-column>
        <el-table-column width="112">
          <template #header>状态 <HelpTip label="状态">保存一次拜访后，这条行动就算已反馈。客户是否有采购意向、是否授权，仍看原话抽取出来的等级，不由「已反馈」推断。</HelpTip></template>
          <template #default="{ row }">
            <el-tag size="small" :type="statusType(row.status)" effect="dark">{{ row.status_text }}</el-tag>
            <el-tag v-if="row.late" size="small" type="warning" class="tag-gap">迟报</el-tag>
            <div v-if="row.still_open" class="small warn-text">问题还没问清<span v-if="row.source.followed_up">，已再派一轮</span></div>
            <div v-if="row.inactive_note" class="small muted">{{ row.inactive_note }}</div>
            <div v-if="row.kind === 'verify' && row.status !== 'done'" class="small muted">{{ touchLabel(row.source.touch_status) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="反馈" min-width="260">
          <template #default="{ row }">
            <div v-if="!row.feedback.length" class="muted small">还没有反馈</div>
            <div v-for="f in row.feedback" :key="f.visit_id" class="fb">
              <div class="fb-head">
                <span>{{ f.last_contact }} · {{ f.source }}</span>
                <el-tag size="small" :type="f.extract_state === 'done' ? 'success' : f.extract_state === 'failed' ? 'danger' : 'info'">{{ f.extract_text }}</el-tag>
                <el-tag v-if="f.after_day" size="small" type="info" effect="plain">晚于所看日期</el-tag>
                <el-tag v-if="f.late" size="small" type="warning" effect="plain">迟报</el-tag>
                <el-tag v-if="f.simulated" size="small" type="warning">模拟 · 批次 #{{ f.sim_batch_id }}</el-tag>
              </div>
              <details v-if="f.known_signal.length > 120" class="quote">
                <summary>{{ f.known_signal.slice(0, 80) }}… 查看原话</summary>{{ f.known_signal }}
              </details>
              <div v-else class="quote">“{{ f.known_signal }}”</div>
              <div v-if="f.extracted" class="small muted">抽出：{{ f.extracted }}</div>
              <div v-else-if="f.extract_state === 'done'" class="small muted">这条原话没抽出等级变化</div>
              <div v-if="f.extract_state === 'failed'" class="small warn-text">{{ f.extract_error || '抽取失败' }}</div>
              <div class="fb-ops">
                <el-button v-if="f.extract_state === 'failed'" link size="small" type="primary" @click="retry(f)">补抽</el-button>
                <el-button link size="small" type="primary" @click="manualId = f.visit_id">手动抽取</el-button>
                <el-popconfirm width="300" :title="row.feedback.length === 1 ? '删除这次拜访并撤回证据？这是最后一条反馈，未关闭的行动将回到待办或逾期。' : '删除这次拜访并撤回证据？其他反馈保留。'" @confirm="deleteFeedback(f.visit_id)">
                  <template #reference><el-button link type="danger" size="small">删除反馈</el-button></template>
                </el-popconfirm>
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="92" fixed="right">
          <template #default="{ row }">
            <template v-if="!['replaced', 'cancelled'].includes(row.status)">
              <el-button size="small" type="primary" @click="openFeedback(row)">反馈</el-button>
              <div><el-button link size="small" @click="record(row)">记联系</el-button></div>
              <div v-if="row.status !== 'done'"><el-button link size="small" type="success" :disabled="simBusy" @click="simulate({ item_ids: [row.id] })">模拟反馈</el-button></div>
            </template>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-dialog v-model="fbOpen" width="min(560px, 96vw)">
      <template #header="{ titleId }"><div :id="titleId" class="el-dialog__title">反馈：{{ fbRow?.customer_id }} {{ fbRow?.customer_name }}
        <HelpTip label="反馈">保存后会新增一次拜访，写进客户明细并关联这条行动。系统只抽取这一条原话，不会重抽这家客户以前的拜访。</HelpTip>
      </div></template>
      <div v-if="fbRow" class="small muted fb-target">{{ fbRow.kind === 'plan' ? `${fbRow.action_id} ${fbRow.action_name}` : fbRow.purpose }}</div>
      <el-form label-width="96px">
        <el-form-item label="拜访日期" required>
          <el-date-picker v-model="fb.last_contact" type="date" value-format="YYYY-MM-DD" :disabled-date="beforeStart" />
        </el-form-item>
        <el-form-item label="证据来源" required>
          <el-select v-model="fb.source" filterable allow-create style="width: 200px">
            <el-option v-for="s in SOURCES" :key="s" :value="s" :label="s" />
          </el-select>
          <HelpTip label="证据来源">访谈、会议、电话按一手口头算；邮件、门店回复按一手书面算；销售周报按转述算，等级最多到 1 级。</HelpTip>
        </el-form-item>
        <el-form-item label="客户原话" required>
          <el-input v-model="fb.known_signal" maxlength="4000" show-word-limit type="textarea" :autosize="{ minRows: 3, maxRows: 6 }" placeholder="写明谁说的、说了什么，例如：门店负责人说演示已举办，试听体验环节要用" />
        </el-form-item>
        <el-form-item label="当前状态"><el-input v-model="fb.status" placeholder="例如：演示已完成" /></el-form-item>
        <el-form-item label="还要核实"><el-input v-model="fb.pending_item" placeholder="例如：培训场地是否就绪" /></el-form-item>
        <el-collapse>
          <el-collapse-item title="顺便记一次联系（可不填）">
            <el-form-item label="联系了谁"><el-input v-model="fb.person" placeholder="实际联系的对方职务" /></el-form-item>
            <el-form-item label="怎么联系"><el-input v-model="fb.channel" placeholder="例如：上门、电话" /></el-form-item>
            <el-form-item label="结果">
              <el-radio-group v-model="fb.outcome"><el-radio value="answered">已答复</el-radio><el-radio value="no_answer">已问未答</el-radio></el-radio-group>
            </el-form-item>
          </el-collapse-item>
        </el-collapse>
      </el-form>
      <template #footer>
        <el-button @click="fbOpen = false">取消</el-button>
        <el-button type="primary" :loading="saving" :disabled="!fb.last_contact || !fb.source || !fb.known_signal.trim()" @click="saveFeedback">保存反馈</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="contactOpen" width="min(430px, 96vw)">
      <template #header="{ titleId }"><div :id="titleId" class="el-dialog__title">记一次联系
        <HelpTip label="记联系">只记有没有联系上，不算完成这条行动。系统按这些记录判断客户是否长期无回应。</HelpTip>
      </div></template>
      <el-form label-width="96px">
        <el-form-item label="日期"><el-date-picker v-model="contact.on_date" value-format="YYYY-MM-DD" /></el-form-item>
        <el-form-item label="联系了谁"><el-input v-model="contact.person" placeholder="实际联系的对方职务" /></el-form-item>
        <el-form-item label="怎么联系"><el-input v-model="contact.channel" placeholder="例如：电话、邮件" /></el-form-item>
        <el-form-item label="结果">
          <el-radio-group v-model="contact.outcome"><el-radio value="no_answer">已问未答</el-radio><el-radio value="answered">已答复</el-radio></el-radio-group>
        </el-form-item>
      </el-form>
      <template #footer><el-button type="primary" :disabled="!contact.person || !contact.channel" @click="saveContact">保存</el-button></template>
    </el-dialog>

    <el-dialog v-model="cleanOpen" width="min(560px, 96vw)">
      <template #header="{ titleId }"><div :id="titleId" class="el-dialog__title">清理模拟反馈{{ cleanup?.batch_id ? `（批次 #${cleanup.batch_id}）` : '（全部批次）' }}
        <HelpTip label="清理模拟反馈">撤回模拟反馈抽出的证据（留档），删掉模拟拜访和它记的联系，再重算分级。人工反馈不动；已存的方案和投入不改。</HelpTip>
      </div></template>
      <div v-if="cleanup">
        <p>将清理 <b>{{ cleanup.visits }}</b> 条模拟拜访，撤回 {{ cleanup.evidence }} 条证据、删除 {{ cleanup.contacts }} 条联系记录。</p>
        <p v-if="cleanup.analyses_with_simulation.length" class="warn-text">第 {{ cleanup.analyses_with_simulation.join('、') }} 次分析当时用到了模拟数据，记录保留不改。</p>
        <div v-for="s in cleanup.skipped" :key="s.visit_id" class="warn-text">不清理拜访 #{{ s.visit_id }}：{{ s.reason }}</div>
        <div v-for="r in cleanup.rows.slice(0, 8)" :key="r.visit_id" class="small muted">{{ r.last_contact }} {{ r.customer_id }}：“{{ r.known_signal }}”</div>
        <div v-if="cleanup.rows.length > 8" class="small muted">……共 {{ cleanup.rows.length }} 条</div>
      </div>
      <template #footer>
        <el-button @click="cleanOpen = false">取消</el-button>
        <el-button type="danger" :disabled="!cleanup?.visits" @click="doCleanup">确认清理</el-button>
      </template>
    </el-dialog>

    <ManualExtraction v-if="manualId !== null" :visit-id="manualId" @close="manualId = null" @saved="load" />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { api } from '../api'
import { touchLabel } from '../labels'
import { loadRefs, store } from '../store'
import HelpTip from '../components/HelpTip.vue'
import ManualExtraction from '../components/ManualExtraction.vue'

const SOURCES = ['访谈记录', '会议纪要', '电话纪要', '电话', '邮件', '门店回复', '销售周报']
const board = ref<any>(null)
const on = useRoute().query.on
const day = ref(typeof on === 'string' ? on : '')
const status = ref('open')
const kind = ref('all')
const customer = ref('')
const manualId = ref<number | null>(null)
const counts = computed(() => board.value?.counts || {})
const rows = computed(() => (board.value?.rows || []).filter((r: any) => {
  if (kind.value !== 'all' && r.kind !== kind.value) return false
  if (customer.value && r.customer_id !== customer.value) return false
  if (status.value === 'open') return r.status === 'todo' || r.status === 'overdue'
  if (status.value === 'all') return true
  return r.status === status.value
}))

function statusType(s: string) {
  return s === 'done' ? 'success' : s === 'overdue' ? 'danger' : s === 'todo' ? 'primary' : 'info'
}

let timer: number | undefined
let loadId = 0
async function load() {
  const id = ++loadId
  const result = await api.get('/api/work-items' + (day.value ? `?on=${encodeURIComponent(day.value)}` : ''))
  if (id !== loadId) return
  board.value = result
  day.value = result.day
  clearTimeout(timer)
  if (!disposed && board.value.rows.some((r: any) => r.extracting)) timer = window.setTimeout(load, 2500)  // 抽取中：每 2.5 秒刷新进度
}

const fbOpen = ref(false)
const fbRow = ref<any>(null)
const saving = ref(false)
const fb = reactive({ last_contact: '', source: '访谈记录', known_signal: '', status: '', pending_item: '',
  person: '', channel: '', outcome: 'answered', request_key: '' })
function newKey() {
  return (crypto as any).randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`
}
function openFeedback(row: any) {
  fbRow.value = row
  const start = row.start_date || ''
  Object.assign(fb, { last_contact: day.value < start ? start : day.value, source: '访谈记录', known_signal: '', status: '',
    pending_item: '', person: '', channel: '', outcome: 'answered', request_key: newKey() })
  fbOpen.value = true
}
function beforeStart(d: Date) {
  const start = fbRow.value?.start_date
  const s = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0')
  return Boolean((start && s < start) || s > board.value?.feedback_limit)
}
async function saveFeedback() {
  saving.value = true
  try {
    const out = await api.post(`/api/work-items/${fbRow.value.id}/feedback`, fb)
    ElMessage.success(out.status_text)
    fbOpen.value = false
    if (day.value < fb.last_contact) day.value = fb.last_contact
    await load()
  } finally {
    saving.value = false
  }
}
async function deleteFeedback(id: number) {
  await api.del(`/api/data/visits/${id}`)
  day.value = ''
  await load()
}
async function retry(f: any) {
  await api.post(`/api/data/visits/${f.visit_id}/extract`)
  await load()
}

const contactOpen = ref(false)
const contact = reactive({ customer_id: '', task_id: null as number | null, on_date: '', person: '', channel: '', outcome: 'no_answer' })
function record(row: any) {
  Object.assign(contact, { customer_id: row.customer_id, task_id: row.source.task_id ?? null,
    on_date: board.value?.clock, person: '', channel: '', outcome: 'no_answer' })
  contactOpen.value = true
}
async function saveContact() {
  await api.post('/api/qualification/contacts', contact)
  contactOpen.value = false
  await load()
}
async function addManual() {
  await api.post('/api/tasks', { customer_id: customer.value || store.customers[0]?.id, question: '新的要问清楚的问题' })
  ElMessage.success('已加一个核实问题，可在「全部」里找到')
  await load()
}

const plans = ref<any[]>([])
const simPlan = ref<number | undefined>()
const batch = ref<any>(null)
let batchTimer: number | undefined
let disposed = false
const submitting = ref(false)
const simBusy = computed(() => submitting.value || batch.value?.state === 'running' || !!batch.value?.extracting)
async function simulate(body: any) {
  if (simBusy.value) return
  submitting.value = true
  try {
    batch.value = await api.post('/api/work-items/simulate', body)
    if (batch.value.id) await pollBatch()
    else await load()
  } finally {
    submitting.value = false
  }
}
async function pollBatch() {
  clearTimeout(batchTimer)
  const id = batch.value?.id
  if (!id || disposed) return
  try {
    const next = await api.get(`/api/work-items/simulate/${id}`)
    if (batch.value?.id !== id || disposed) return
    batch.value = next
    if (next.written && day.value < next.latest_visit) day.value = next.latest_visit
    await load()
    if (!disposed && (next.state === 'running' || next.extracting)) batchTimer = window.setTimeout(pollBatch, 2500)
  } catch {
    if (batch.value?.id === id) batch.value = null
  }
}
const cleanOpen = ref(false)
const cleanup = ref<any>(null)
async function previewCleanup(batchId: number | null) {
  cleanup.value = await api.post('/api/work-items/simulate/cleanup', { batch_id: batchId, preview: true })
  cleanOpen.value = true
}
async function doCleanup() {
  const out = await api.post('/api/work-items/simulate/cleanup', { batch_id: cleanup.value.batch_id, preview: false })
  ElMessage.success(`已清理 ${out.visits} 条模拟反馈`)
  cleanOpen.value = false
  batch.value = null
  day.value = ''
  await load()
}

onMounted(async () => {
  await loadRefs()
  await load()
  plans.value = (await api.get('/api/analyses')).filter((p: any) => p.status === 'effective')
  const batches = await api.get('/api/work-items/simulate')
  const active = batches.find((b: any) => b.state === 'running' || b.extracting)
  if (!batch.value && !submitting.value && active) {
    batch.value = active
    await pollBatch()
  }
})
onBeforeUnmount(() => { disposed = true; clearTimeout(timer); clearTimeout(batchTimer) })
</script>

<style scoped>
.kpis { display: flex; gap: 12px; margin-bottom: 12px; flex-wrap: wrap; }
.kpi { background: #fff; border: 1px solid #e4e7ed; border-radius: 6px; padding: 8px 14px; display: flex; align-items: baseline; gap: 6px; }
.kpi-val { font-size: 22px; font-weight: 700; color: #1f5fac; }
.kpi.warn .kpi-val { color: #d03050; }
.kpi.ok .kpi-val { color: #18a058; }
.muted-kpi { color: #606266; font-size: 13px; align-items: center; }
.label { font-size: 13px; color: #606266; }
.small { font-size: 12px; }
.warn-text { color: #b26a00; font-size: 12px; }
.star { color: #e6a23c; }
.tag-gap { margin-left: 4px; }
.fb + .fb { border-top: 1px dashed #e4e7ed; margin-top: 6px; padding-top: 6px; }
.fb-head { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; font-size: 12px; color: #606266; }
.quote { overflow-wrap: anywhere; font-size: 13px; margin: 2px 0; }
.fb-ops { display: flex; gap: 8px; }
.fb-target { margin: -6px 0 10px; }
</style>
