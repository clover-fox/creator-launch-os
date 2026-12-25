<template>
  <el-drawer :model-value="modelValue" @update:model-value="emit('update:modelValue', $event)" size="min(520px, 100vw)" title="AI 决策助手">
    <template #header="{ titleId }"><div :id="titleId" class="el-drawer__title">
      AI 决策助手 <HelpTip label="助手用法">
        <div>可用自然语言查询证据和历史方案、对比记录或试算。回答中找不到出处的数字会标出，客户事实以证据台账为准。</div>
        <div>例如询问首轮预算减到 12 万、活动只剩 3 场时，投向会怎样变化。</div>
      </HelpTip>
    </div></template>
    <div class="chat">
      <div class="msgs" ref="box">
        <div v-if="!messages.length" class="empty">
          <el-button v-for="q in samples" :key="q" text bg size="small" class="sample" @click="ask(q)">{{ q }}</el-button>
        </div>
        <div v-for="(m, i) in messages" :key="i" :class="['msg', m.role]">
          <template v-if="m.role === 'user'">
            <div class="bubble user-bubble">{{ m.content }}</div>
          </template>
          <template v-else>
            <div class="steps" v-if="m.steps?.length">
              <div v-for="(s, j) in m.steps" :key="j" class="step">
                <el-icon :color="s.ok === false ? '#f56c6c' : '#67c23a'"><component :is="s.done ? Check : Loading" /></el-icon>
                <span>{{ toolLabel[s.name] || s.name }}</span>
                <span class="muted" v-if="s.args?.name">「{{ s.args.name }}」</span>
                <el-link v-if="s.ui?.analysis_id" type="primary" @click="goScenario(s.ui)">查看</el-link>
                <el-link v-if="s.ui?.compare" type="primary" @click="goCompare(s.ui.compare)">对比</el-link>
              </div>
            </div>
            <div v-if="m.revising && !m.content" class="muted checking">
              <el-icon class="is-loading"><Loading /></el-icon> 核对数字出处：{{ m.revising.join('、') }} 在系统数据中找不到，正在让助手修正…
            </div>
            <div class="bubble md-body" v-if="m.content" v-html="md.render(m.content)"></div>
            <div v-if="m.grounding" class="guard">
              <el-tag v-if="m.grounding.ok" type="success" size="small" effect="plain">
                ✓ 回答中的数字和编号均可在系统数据中找到出处<template v-if="m.grounding.revised?.length">（已自动修正 {{ m.grounding.revised.length }} 处）</template>
              </el-tag>
              <el-tag v-else type="warning" size="small" effect="plain">
                ⚠ 以下内容在系统数据中找不到出处，请核对：{{ [...m.grounding.numbers, ...m.grounding.ids].join('、') }}
              </el-tag>
            </div>
            <el-collapse v-if="m.content && m.steps?.some((s) => s.content)" class="refs">
              <el-collapse-item :title="`查看回答用到的原始数据（${m.steps.filter((s) => s.content).length} 项查询结果）`">
                <div v-for="(s, j) in m.steps.filter((s) => s.content)" :key="j" class="ref">
                  <div class="ref-title">{{ j + 1 }}. {{ toolLabel[s.name] || s.name }}<span class="muted" v-if="s.args && Object.keys(s.args).length"> {{ argText(s.args) }}</span></div>
                  <pre>{{ pretty(s.content) }}</pre>
                </div>
              </el-collapse-item>
            </el-collapse>
            <div v-if="m.error" class="bubble err">{{ m.error }}</div>
          </template>
        </div>
      </div>
      <div class="input">
        <el-input v-model="text" type="textarea" :rows="3" placeholder="输入问题" @keydown.enter.exact.prevent="ask()" :disabled="busy" />
        <div class="input-bar">
          <el-button text size="small" @click="clear" :disabled="busy">清空对话</el-button>
          <el-button type="primary" :loading="busy" @click="ask()">发送</el-button>
        </div>
      </div>
    </div>
  </el-drawer>
</template>

<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Check, Loading } from '@element-plus/icons-vue'
import { streamSse } from '../api'
import { md } from '../labels'
import HelpTip from './HelpTip.vue'

defineProps<{ modelValue: boolean }>()
const emit = defineEmits(['update:modelValue'])
const router = useRouter()

type Step = { name: string; args?: any; ui?: any; ok?: boolean; done?: boolean; content?: string }
type Grounding = { ok: boolean; numbers: string[]; ids: string[]; revised: string[] }
type Msg = { role: 'user' | 'assistant'; content: string; steps?: Step[]; error?: string; revising?: string[]; grounding?: Grounding }

const REF_KEEP = 8000 // 本地保存时每项工具结果最多保留的字符数

const KEY = 'lc-assistant-history'
const messages = ref<Msg[]>(JSON.parse(localStorage.getItem(KEY) || '[]'))
const text = ref('')
const busy = ref(false)
const box = ref<HTMLElement>()

const samples = [
  '如果这一阶段预算从18万砍到12万、活动只剩3场，筛选意向的方案会变吗？先砍哪个动作？',
  'C03 只愿看演示、没谈采购，现在被怎么处理？该交给谁核实？',
  '当前生效方案为什么先投这几家？还有哪些客户没排上、为什么？',
  '最近两次方案分析有什么不同？',
]
const toolLabel: Record<string, string> = {
  get_conditions: '读取当前条件',
  list_opportunities: '查询客户分级',
  get_customer: '查看客户证据',
  list_analyses: '列出方案分析记录',
  get_analysis: '读取分析记录',
  try_analysis: '试算方案（不存档、不生效）',
  compare_analyses: '对比两条分析记录',
  list_pending_verifications: '查询已反馈、未反馈和逾期行动',
}

watch(
  messages,
  (v) => {
    const slim = v.slice(-30).map((m) => ({ ...m, steps: m.steps?.map((s) => ({ ...s, content: s.content?.slice(0, REF_KEEP) })) }))
    try {
      localStorage.setItem(KEY, JSON.stringify(slim))
    } catch {
      localStorage.setItem(KEY, JSON.stringify(slim.slice(-6)))
    }
  },
  { deep: true },
)

function pretty(c?: string) {
  if (!c) return ''
  try {
    return JSON.stringify(JSON.parse(c), null, 2)
  } catch {
    return c // 本地保存时被截断，原样显示
  }
}
const ARG_LABEL: Record<string, string> = { customer_id: '客户', segment_id: '客群', analysis_id: '分析记录', a_id: '参照记录', b_id: '对比记录', as_of: '分析日期', goal: '目标', resources: '资源', name: '名称' }
function argText(a: any) {
  return Object.entries(a)
    .filter(([k]) => k !== 'overrides')
    .map(([k, v]) => `${ARG_LABEL[k] ?? '参数'}：${typeof v === 'object' ? JSON.stringify(v) : v}`)
    .join('，')
}

function scroll() {
  nextTick(() => box.value && (box.value.scrollTop = box.value.scrollHeight))
}

async function ask(q?: string) {
  const question = (q ?? text.value).trim()
  if (!question || busy.value) return
  text.value = ''
  const history = messages.value.map((m) => ({ role: m.role, content: m.content }))
  messages.value.push({ role: 'user', content: question })
  const reply: Msg = { role: 'assistant', content: '', steps: [] }
  messages.value.push(reply)
  const r = messages.value[messages.value.length - 1]
  busy.value = true
  scroll()
  try {
    await streamSse('/api/assistant/chat', { question, history }, (e) => {
      if (e.type === 'tool_call') r.steps!.push({ name: e.name, args: e.args })
      else if (e.type === 'tool_result') {
        const s = [...r.steps!].reverse().find((x) => x.name === e.name && !x.done)
        if (s) Object.assign(s, { done: true, ui: e.ui, ok: e.ok, content: e.content })
      } else if (e.type === 'revising') r.revising = e.items
      else if (e.type === 'answer') r.content = e.content
      else if (e.type === 'grounding') r.grounding = e as unknown as Grounding
      else if (e.type === 'error') r.error = e.content
      scroll()
    })
  } catch (err: any) {
    r.error = String(err?.message || err)
  } finally {
    busy.value = false
    scroll()
  }
}

function clear() {
  messages.value = []
}
function goScenario(ui: any) {
  router.push({ path: '/analysis', query: ui.analysis_id ? { id: ui.analysis_id } : {} })
}
function goCompare(ids: number[]) {
  router.push({ path: '/analysis', query: { id: ids[1] } })
}
</script>

<style scoped>
.chat { display: flex; flex-direction: column; height: 100%; }
.msgs { flex: 1; overflow-y: auto; padding-right: 4px; }
.empty .sample { display: block; margin: 6px 0; white-space: normal; text-align: left; height: auto; line-height: 1.5; padding: 6px 10px; }
.msg { margin: 10px 0; }
.msg.user { text-align: right; }
.bubble { display: inline-block; text-align: left; padding: 8px 12px; border-radius: 8px; background: #f4f6f9; max-width: 100%; }
.user-bubble { background: #1f6feb; color: #fff; }
.err { background: #fef0f0; color: #c45656; }
.steps { font-size: 12px; margin-bottom: 6px; color: #606266; }
.step { display: flex; align-items: center; gap: 6px; margin: 2px 0; }
.checking { font-size: 12px; display: flex; align-items: center; gap: 4px; margin: 4px 0; }
.guard { margin-top: 6px; }
.guard .el-tag { white-space: normal; height: auto; line-height: 1.5; padding: 2px 8px; text-align: left; }
.refs { margin-top: 6px; --el-collapse-header-height: 32px; }
.refs :deep(.el-collapse-item__header) { font-size: 12px; color: #606266; }
.ref-title { font-size: 12px; font-weight: 600; margin: 6px 0 2px; }
.ref-title .muted { font-weight: 400; margin-left: 6px; }
.ref pre { font-size: 11px; background: #f7f8fa; border: 1px solid var(--lc-border); border-radius: 4px; padding: 6px 8px; max-height: 240px; overflow: auto; white-space: pre-wrap; word-break: break-all; margin: 0; }
.input { border-top: 1px solid var(--lc-border); padding-top: 10px; }
.input-bar { display: flex; justify-content: space-between; margin-top: 6px; }
</style>
