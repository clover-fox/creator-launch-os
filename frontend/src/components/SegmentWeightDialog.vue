<template>
  <el-dialog v-model="open" title="客群权重" width="min(780px, 96vw)" top="6vh" @open="load">
    <template #header="{ titleId }"><div :id="titleId" class="el-dialog__title">客群权重
      <HelpTip label="客群权重">
        <div>客户得分等于八个维度等级之和乘客群权重。权重越大，排方案时越靠前。1.0 表示原分。</div>
        <div>阶段、关卡、行动建议和核实任务仍按证据判定。新分析使用保存后的权重，历史方案保留当时的权重。每次保存都留记录，可恢复上一版。</div>
      </HelpTip>
    </div></template>
    <div v-loading="loading" class="sw">
      <div class="block-title">每个客群的权重 <HelpTip label="权重范围">{{ meta.min }}～{{ meta.max }}，保留一位小数。</HelpTip></div>
      <div class="seg-rows">
        <div v-for="s in segments" :key="s.segment_id" class="seg-row">
          <span class="seg-name">{{ s.name }} <span class="code">{{ s.segment_id }}</span></span>
          <el-input-number v-model="draft[s.segment_id]" :min="meta.min" :max="meta.max" :step="0.1" :precision="1"
                           size="small" controls-position="right" style="width: 120px" />
          <span class="muted seg-count">{{ countOf(s.segment_id) }} 家客户</span>
          <span v-if="draft[s.segment_id] !== s.weight" class="changed">原来 {{ s.weight.toFixed(1) }} → 现在 {{ (draft[s.segment_id] ?? 1).toFixed(1) }}</span>
        </div>
      </div>

      <div class="block-title">
        预览：改完以后前 10 名
        <HelpTip label="排名预览">预览会即时计算。名次按得分从高到低，同分按客户编号排序。</HelpTip>
      </div>
      <el-table :data="preview" size="small" border empty-text="还没有客户">
        <el-table-column label="名次" width="110" align="center">
          <template #default="{ row }">
            <span class="old">{{ row.oldRank }}</span> → <b>{{ row.newRank }}</b>
            <span v-if="row.oldRank > row.newRank" class="up">↑{{ row.oldRank - row.newRank }}</span>
            <span v-else-if="row.oldRank < row.newRank" class="down">↓{{ row.newRank - row.oldRank }}</span>
          </template>
        </el-table-column>
        <el-table-column label="客户" min-width="150">
          <template #default="{ row }">{{ row.name }} <span class="code">{{ row.customer_id }}</span></template>
        </el-table-column>
        <el-table-column label="客群" width="100"><template #default="{ row }">{{ segName(row.segment_id) }}</template></el-table-column>
        <el-table-column label="得分（原 → 新）" min-width="210">
          <template #default="{ row }">
            <span class="old">{{ fmt(row.oldScore) }}</span> →
            <b>{{ fmt(row.newScore) }}</b>
            <span class="muted">= {{ fmt(row.raw_score) }} × {{ row.newWeight.toFixed(1) }}</span>
          </template>
        </el-table-column>
      </el-table>

      <el-collapse v-model="showHistory" class="history" @change="loadHistory">
        <el-collapse-item name="h">
          <template #title>修改记录</template>
          <div v-if="!history.length" class="muted">还没有改过，所有客群都是 1.0。</div>
          <div v-for="h in history" :key="h.id" class="log">
            <span class="muted">{{ when(h.created_at) }}</span>
            <el-tag size="small" :type="h.note.startsWith('恢复') ? 'warning' : 'info'">{{ h.note }}</el-tag>
            <span v-for="c in h.changes" :key="c.segment_id" class="log-change">{{ c.name }} {{ Number(c.old).toFixed(1) }} → {{ Number(c.new).toFixed(1) }}</span>
          </div>
        </el-collapse-item>
      </el-collapse>
    </div>
    <template #footer>
      <div class="sw-footer">
      <el-button :disabled="!meta.can_restore || saving" @click="restore">恢复上一版</el-button>
      <el-button :disabled="saving" @click="resetAll">全部改回 1.0</el-button>
      <span class="spacer" />
      <el-button @click="open = false">取消</el-button>
      <el-button type="primary" :loading="saving" :disabled="!dirty" @click="save">保存并重新排方案</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'
import { bump, segName } from '../store'
import HelpTip from './HelpTip.vue'

const open = defineModel<boolean>({ default: false })
const emit = defineEmits<{ saved: [] }>()

const loading = ref(false)
const saving = ref(false)
const segments = ref<any[]>([])
const customers = ref<any[]>([])
const meta = reactive({ min: 0.1, max: 5, can_restore: false })
const draft = reactive<Record<string, number>>({})
const history = ref<any[]>([])
const showHistory = ref<string[]>([])

const fmt = (n: number) => (Number.isInteger(n) ? String(n) : String(Number(n.toFixed(3))))
const when = (t: string) => String(t).replace('T', ' ').slice(0, 16)
const countOf = (sid: string) => customers.value.filter(c => c.segment_id === sid).length

function apply(state: any) {
  segments.value = state.segments
  customers.value = state.customers
  Object.assign(meta, { min: state.min, max: state.max, can_restore: state.can_restore })
  for (const k of Object.keys(draft)) delete draft[k]
  for (const s of state.segments) draft[s.segment_id] = s.weight
}
async function load() {
  loading.value = true
  try {
    apply(await api.get('/api/segment-weights'))
    if (showHistory.value.length) await loadHistory()
  } finally {
    loading.value = false
  }
}
async function loadHistory() {
  history.value = await api.get('/api/segment-weights/history')
}

const saved = computed(() => Object.fromEntries(segments.value.map(s => [s.segment_id, s.weight])))
const dirty = computed(() => segments.value.some(s => draft[s.segment_id] !== s.weight))

/** 一套权重下的名次：得分从高到低，同分按客户编号 */
function ranking(weights: Record<string, number>) {
  const rows = customers.value.map(c => {
    const w = weights[c.segment_id] ?? 1
    return { ...c, w, score: Math.round(c.raw_score * w * 1000) / 1000 }
  })
  rows.sort((a, b) => b.score - a.score || a.customer_id.localeCompare(b.customer_id))
  return new Map(rows.map((r, i) => [r.customer_id, { rank: i + 1, score: r.score, w: r.w }]))
}
const preview = computed(() => {
  const before = ranking(saved.value)
  const after = ranking(draft)
  return customers.value
    .map(c => ({ ...c, oldRank: before.get(c.customer_id)!.rank, oldScore: before.get(c.customer_id)!.score,
      newRank: after.get(c.customer_id)!.rank, newScore: after.get(c.customer_id)!.score, newWeight: after.get(c.customer_id)!.w }))
    .sort((a, b) => a.newRank - b.newRank)
    .slice(0, 10)
})

function resetAll() {
  for (const s of segments.value) draft[s.segment_id] = 1
}
function done(state: any, text: string) {
  apply(state)
  if (showHistory.value.length) loadHistory()
  ElMessage.success(text)
  bump()
  emit('saved')
}
async function save() {
  saving.value = true
  try {
    done(await api.put('/api/segment-weights', { weights: { ...draft } }), '已保存')
  } finally {
    saving.value = false
  }
}
async function restore() {
  saving.value = true
  try {
    done(await api.post('/api/segment-weights/restore'), '已恢复上一版')
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.sw { display: grid; gap: 12px; }
.block-title { font-weight: 600; color: #193c61; }
.seg-rows { display: grid; gap: 8px; }
.seg-row { display: flex; align-items: center; gap: 12px; }
.seg-name { width: 140px; }
.seg-count { width: 70px; }
.code { color: #8a97a8; font-size: 12px; }
.changed { color: #b25e00; font-size: 12px; }
.old { color: #a0a8b4; }
.up { color: #2f7d4f; margin-left: 4px; font-size: 12px; }
.down { color: #b42323; margin-left: 4px; font-size: 12px; }
.history { border: none; }
.log { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 4px 0; font-size: 13px; }
.log-change { background: #fdf6ec; color: #8a5613; padding: 0 6px; border-radius: 4px; }
.sw-footer { display: flex; gap: 8px; }
.spacer { flex: 1; }
</style>
