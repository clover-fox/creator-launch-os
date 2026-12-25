<template>
  <section class="trace" aria-label="求解过程与结果">
    <div class="trace-heading"><div><span class="eyebrow">DECISION EXPLAINED</span><h3>这份资源方案，怎样算出来？</h3></div><el-tag :type="optimal ? 'success' : 'warning'">{{ optimal ? '各级目标已证明最优' : '查看各级求解状态' }}</el-tag></div>
    <div class="trace-flow">
      <div><small>01 · 数据截面</small><strong>{{ record.snapshot?.cutoff?.visit_ids?.length ?? 0 }} 条拜访</strong><p>只读取 {{ record.as_of }} 及以前的记录，保留当时证据。</p></div>
      <div><small>02 · 资格过滤</small><strong>{{ record.result.candidates }} 个候选</strong><p>{{ record.snapshot?.blocked?.length ?? 0 }} 个客户动作组合未过关；每家客户最多安排一个动作。</p></div>
      <div><small>03 · 逐级优化</small><strong>{{ record.result.stages.length }} 级目标</strong><p>固定前一级结果，再优化下一级，最后按编号确定并列顺序。</p></div>
      <div><small>04 · 可执行方案</small><strong>{{ record.result.totals.customers }} 家渠道</strong><p>{{ record.result.totals.cost_wan }} 万元 · {{ record.result.totals.person_days }} 人天，不突破本轮资源上限。</p></div>
    </div>
    <div class="trace-stages"><div v-for="(stage, i) in record.result.stages" :key="i"><span class="stage-number">{{ Number(i) + 1 }}</span><div><b>{{ stage.name }}</b><small>{{ stage.status === 'OPTIMAL' ? '已证明最优，固定该值后进入下一级' : '时间内可行解，尚未证明全局最优' }}</small></div><strong>{{ stage.value }}</strong><code>{{ stage.status }}</code></div></div>
    <div class="trace-resources"><div v-for="(u, key) in record.result.usage" :key="key"><span>{{ u.label }} <b>{{ u.used }} / {{ u.cap ?? '不限' }} {{ u.unit }}</b></span><div class="resource-track"><i :style="{ width: `${u.cap ? Math.min(100, u.used / u.cap * 100) : 0}%` }" /></div><small>剩余 {{ u.remaining ?? '不限' }} {{ u.unit }}</small></div></div>
    <details><summary>查看模型约束与目标含义</summary><p>决策变量为“客户 × 动作”是否入选；预算、人天、活动次数、深度项次数和单动作上限均为硬约束。核心算法沿用原项目的 OR-Tools CP-SAT，下面展示的是实际返回的逐级求解结果，并非搜索树或动态规划状态表。</p><p>原有末级目标是尽量使用预算；相同覆盖或得分时，花费更多的方案会优先。客户得分是证据等级的加权合计，不代表预期销售额或利润。</p><p v-if="!optimal">含 FEASIBLE 的阶段只有可行性保证，不能称为已证明的全局最优。</p></details>
  </section>
</template>
<script setup lang="ts">
import { computed } from 'vue'
const props = defineProps<{record: any}>()
const optimal = computed(() => props.record.result.stages.length > 0 && props.record.result.stages.every((s:any) => s.status === 'OPTIMAL'))
</script>
<style scoped>
.trace{background:#fff;border:1px solid #dce3f0;border-radius:16px;padding:26px;margin:18px 0 24px}.trace-heading{display:flex;align-items:center;justify-content:space-between;gap:12px}.eyebrow{font-size:10px;letter-spacing:2px;color:#7180ad}.trace h3{font-size:20px;color:#192c50;margin:8px 0 22px}.trace-flow{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}.trace-flow>div{background:#f4f6fc;border-radius:10px;padding:18px}.trace-flow small{color:#8c98ad;font-size:11px}.trace-flow strong{display:block;font-size:23px;color:#3858c0;margin-top:10px}.trace-flow p{font-size:12px;color:#8590a3;line-height:1.8;margin-bottom:0}.trace-stages{margin:20px 0}.trace-stages>div{display:flex;align-items:center;gap:13px;border-bottom:1px solid #edf0f7;padding:13px 0}.stage-number{width:26px;height:26px;border-radius:50%;background:#eaf0ff;color:#5268b3;display:grid;place-items:center;font-size:12px}.trace-stages b{font-size:13px;font-weight:500}.trace-stages small{display:block;color:#8b95a8;font-size:10px;margin-top:5px}.trace-stages strong{margin-left:auto;font-size:22px}.trace-stages code{font-size:10px;color:#52917d;min-width:58px}.trace-resources{display:grid;grid-template-columns:repeat(4,1fr);gap:20px}.trace-resources span{font-size:10px;color:#8692a6;display:flex;justify-content:space-between;gap:5px}.trace-resources b{font-weight:500;color:#465672}.resource-track{height:5px;background:#edf1f7;border-radius:8px;margin:12px 0 6px}.resource-track i{display:block;height:100%;background:#5c7ce9;border-radius:8px}.trace-resources small{color:#a0a9b8;font-size:10px}details{font-size:11px;color:#8995a8;line-height:1.9;margin-top:20px;padding-top:15px;border-top:1px solid #edf0f7}summary{cursor:pointer;color:#6376a5}@media(max-width:900px){.trace-flow,.trace-resources{grid-template-columns:1fr 1fr}.trace{padding:17px}.trace-heading{align-items:flex-start}.trace h3{font-size:16px}.trace-heading .el-tag{font-size:10px}.trace-stages code{display:none}}
</style>
