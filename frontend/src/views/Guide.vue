<template>
<div class="page method-page"><span class="sales-eyebrow">HACKATHON STORY / CREATOR OPS</span><h1>消费电子新品出圈，<br>把达人预算投到声量拐点。</h1><p class="page-desc">虚构品牌 NOVA 发布 Halo Glass 智能眼镜。增长团队要在预算、样机和沟通人天都有限的情况下，决定下一轮先合作哪些达人。</p>
<div class="grid-3"><el-card v-for="s in segments" :key="s.name"><small class="method-number">{{ s.id }}</small><h3>{{ s.name }}</h3><p>{{ s.text }}</p></el-card></div>
<el-card><template #header><span class="card-title">一个闭环，四个步骤</span></template><div class="method-steps"><div v-for="(s,i) in steps" :key="s.title"><span>0{{ i+1 }}</span><h3>{{ s.title }}</h3><p>{{ s.text }}</p></div></div></el-card>
<div class="grid-2"><el-card><template #header><span class="card-title">内核保持什么？</span></template><p>沿用原项目的证据校验、八维达人资格、动作前置关卡与 OR-Tools CP-SAT 求解器。每轮把预算、样机、人天与内容名额当成状态，选择达人与内容动作的组合。</p><p>筛选种草机会时优先最大化覆盖和证据完整度，推进合作时优先最大化资格得分。固定前一级结果，再优化下一级，形成一条可解释的状态转移链。</p><p>这是一套分阶段约束优化，适合在黑客松里演示“有限资源如何滚动分配”。执行反馈会改变下一轮状态，帮助团队持续复盘。</p></el-card><el-card><template #header><span class="card-title">过程与结果怎么读？</span></template><p>资源推演页展示求解器返回的阶段目标值、最优性状态、资源用量及剩余额度，还可查看未过关和过关未入选的达人×动作组合。</p><p>OPTIMAL 表示该级目标已证明最优，FEASIBLE 表示在时限内找到可行解。生成的组合会进入行动清单，模拟反馈会明确标记。</p><p>相同覆盖或得分时，当前内核优先使用更多资源，这是继承的业务偏好，不等于转化率预测。</p></el-card></div>
<el-alert type="info" :closable="false" title="所有达人名称、合作记录和资源成本均为模拟。AI 未配置时使用离线回放和规则说明，接入 AI 后新录入的合作记录才可自动抽取。" />
<router-link class="hero-cta" style="margin-top:24px" to="/analysis">开始第一轮资源推演 ↗</router-link>
</div>
</template>
<script setup lang="ts">
const segments=[{id:'01',name:'科技测评',text:'用深度评测和真实佩戴体验，验证产品卖点、受众匹配与内容档期。'},{id:'02',name:'生活方式',text:'用通勤、旅行和日常场景内容，核实创作意愿、样机排期与交付能力。'},{id:'03',name:'摄影创作者',text:'先共创一条高质感样片，再在授权范围内推进直播或线下体验。'}]
const steps=[{title:'读懂达人',text:'记录合作原话，区分兴趣、内容能力、档期承诺与品牌限制。'},{title:'推演分配',text:'选择分析日期、目标与资源上限，查看过滤及逐级优化结果。'},{title:'跟踪执行',text:'将组合下发行动清单，记录真实或模拟的内容反馈。'},{title:'复盘再分配',text:'按反馈更新资格，在新的阶段重新求解，对比组合并重放验证。'}]
</script>
<style scoped>.method-page{max-width:1350px;margin:auto}.method-page h1{font-size:34px;line-height:1.5;color:#20324f;font-weight:600}.method-page h3{font-size:16px;color:#304664}.method-page p{font-size:13px;line-height:2;color:#8190a6}.method-number{color:#8a9bd3;font-size:22px}.method-steps{display:grid;grid-template-columns:repeat(4,1fr);gap:28px}.method-steps>div>span{color:#94a9e8;font-size:25px}@media(max-width:900px){.method-steps{grid-template-columns:1fr 1fr}.method-page h1{font-size:25px}}</style>
