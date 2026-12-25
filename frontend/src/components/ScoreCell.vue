<template>
  <!-- 客户得分 = 原始分（八个维度相加）× 客群权重。权重 1.0 时只在旁边小字标出 ×1.0 -->
  <span class="score-cell">
    <template v-if="weight === 1">
      <b class="score">{{ fmt(score) }}</b><span class="w-plain">×1.0</span>
    </template>
    <template v-else>
      <span class="raw">{{ fmt(raw) }}</span><span class="op">×</span><span class="w-on">{{ weight.toFixed(1) }}</span><span class="op">=</span><b class="score">{{ fmt(score) }}</b>
    </template>
  </span>
</template>

<script setup lang="ts">
defineProps<{ raw: number; weight: number; score: number }>()
const fmt = (n: number) => (Number.isInteger(n) ? String(n) : String(Number(n.toFixed(3))))
</script>

<style scoped>
.score-cell { white-space: nowrap; }
.score { font-size: 15px; color: #193c61; }
.raw { color: #526174; }
.op { color: #a0a8b4; margin: 0 3px; }
.w-on { color: #b25e00; font-weight: 600; }
.w-plain { color: #a0a8b4; font-size: 11px; margin-left: 3px; }
</style>
