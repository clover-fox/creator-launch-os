<template>
  <div>
    <div v-for="(c, key) in caps" :key="key" class="cap-row">
      <span>{{ c.label }}</span>
      <el-progress :percentage="pct(c.used, c.cap)" :color="capColor(c.used, c.cap)" :stroke-width="12" :show-text="false" />
      <span :style="{ color: c.over ? '#f56c6c' : undefined }" class="mono">
        {{ fmt(c.used) }} / {{ c.cap === null ? '不限' : fmt(c.cap) }}
      </span>
    </div>
  </div>
</template>
<script setup lang="ts">
import { capColor, pct } from '../labels'
defineProps<{ caps: Record<string, any> }>()
const fmt = (n: number) => (Number.isInteger(n) ? n : Number(n).toFixed(1))
</script>
