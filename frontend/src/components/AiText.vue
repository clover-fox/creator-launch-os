<template>
  <div>
    <div class="toolbar">
      <el-button type="primary" plain size="small" :loading="busy" @click="run">
        <el-icon style="margin-right: 4px"><MagicStick /></el-icon>{{ text ? '重新生成' : label }}
      </el-button>
      <HelpTip v-if="hint || text" :label="label">
        <div v-if="hint">{{ hint }}</div>
        <div v-if="text">内容由 AI 生成。客户事实以证据台账为准。</div>
      </HelpTip>
    </div>
    <div v-if="text" class="md-body ai-box" v-html="md.render(text)"></div>
    <div v-if="error" class="ai-box err">{{ error }}</div>
  </div>
</template>
<script setup lang="ts">
import { ref, watch } from 'vue'
import { MagicStick } from '@element-plus/icons-vue'
import { streamSse } from '../api'
import { md } from '../labels'
import HelpTip from './HelpTip.vue'

const props = defineProps<{ url: string; label: string; initial?: string; hint?: string }>()
const emit = defineEmits(['done'])
const text = ref(props.initial || '')
const busy = ref(false)
const error = ref('')
watch(() => props.initial, (v) => (text.value = v || ''))

async function run() {
  text.value = ''
  error.value = ''
  busy.value = true
  try {
    await streamSse(props.url, {}, (e) => {
      if (e.type === 'delta') text.value += e.content
      else if (e.type === 'error') error.value = e.content
    })
    emit('done', text.value)
  } finally {
    busy.value = false
  }
}
</script>
<style scoped>
.ai-box { background: #f7f9fc; border: 1px solid #e4ecf7; border-radius: 6px; padding: 10px 14px; }
.err { background: #fef0f0; color: #c45656; border-color: #fbc4c4; }
</style>
