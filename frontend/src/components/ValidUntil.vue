<template>
  <span v-if="row.valid_until">{{ row.valid_until }}</span>
  <span v-else-if="row.kind === 'dim' && row.dimension === 'M' && row.value === 3">不过期</span>
  <span v-else>—</span>
</template>

<script setup lang="ts">
/** 证据的“有效到”：为空时只有“已完成（M3）”是规则设定的不过期，其余如实显示“—” */
defineProps<{ row: any }>()
</script>
