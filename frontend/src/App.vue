<template>
  <el-container style="height: 100%">
    <el-aside width="208px" class="aside">
      <div class="brand">
        <div class="brand-emblem">↗</div>
        <div class="brand-name">创作者罗盘 <HelpTip label="创作者罗盘">面向消费电子新品的达人运营资源分配台。看证据、判断下一步行动，再排一组能跑起来的内容组合。</HelpTip></div>
        <div class="brand-caption">CHANNEL COMPASS</div>
      </div>
      <div class="workspace-label">NOVA · Halo Glass<br><span>新品达人增长工作台</span></div>
      <el-menu :default-active="route.path" router class="menu">
        <template v-for="(r, i) in routes" :key="r.path">
          <li v-if="i > 0 && r.meta.group !== routes[i - 1].meta.group" class="menu-divider" role="separator"></li>
          <el-menu-item :index="r.path" :aria-label="r.meta.title" :title="r.meta.title">
            <el-icon><component :is="icons[r.name as string]" /></el-icon>
            <span>{{ r.meta.title }}</span>
          </el-menu-item>
        </template>
      </el-menu>
      <div class="aside-foot" v-if="store.status">
        <div>AI 模型：{{ store.status.model }}</div>
        <div>
          智能解读：
          <el-tag size="small" :type="store.status.llm_configured ? 'info' : 'warning'">
            {{ store.status.llm_configured ? '已连接' : '离线规则模式' }}
          </el-tag>
        </div>
      </div>
    </el-aside>
    <el-container>
      <el-main style="padding: 0; position: relative">
        <div class="demo-ribbon"><span>HACKATHON DEMO</span> 虚构产品与达人池 · 回放日期可晚于今天 · 未连接 AI 时反馈证据需手动核实</div>
        <router-view v-slot="{ Component }">
          <component :is="Component" :key="route.path" />
        </router-view>
        <el-button v-if="route.name !== 'roadshow'" class="assistant-btn" type="primary" round size="large" @click="assistantOpen = true">
          <el-icon style="margin-right: 6px"><ChatDotRound /></el-icon>AI 决策助手
        </el-button>
      </el-main>
    </el-container>
    <AssistantDrawer v-model="assistantOpen" />
  </el-container>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import {
  ChatDotRound,
  DataBoard,
  Document,
  List,
  Odometer,
  Reading,
  Setting,
  TrendCharts,
} from '@element-plus/icons-vue'
import { routes } from './router'
import { loadRefs, store } from './store'
import AssistantDrawer from './components/AssistantDrawer.vue'
import HelpTip from './components/HelpTip.vue'

const route = useRoute()
const assistantOpen = ref(false)
const icons: Record<string, any> = {
  dashboard: Odometer,
  evidence: Document,
  opportunities: TrendCharts,
  analysis: DataBoard,
  tasks: List,
  data: Setting,
  roadshow: Reading,
}
onMounted(loadRefs)
</script>

<style scoped>
.aside {
  background: #14223d;
  color: #cfd8e3;
  display: flex;
  flex-direction: column;
}
.brand { padding: 20px 18px 14px; border-bottom: 1px solid rgba(255, 255, 255, 0.08); }
.brand-name { font-size: 20px; font-weight: 700; color: #fff; letter-spacing: 2px; }
.brand :deep(.help-tip) { color: #a3afbe; }
.brand :deep(.help-tip:hover), .brand :deep(.help-tip.active) { color: #434b54; }
.menu { border-right: none; background: transparent; flex: 1; --el-menu-text-color: #cfd8e3; --el-menu-hover-bg-color: rgba(255,255,255,0.06); --el-menu-active-color: #fff; }
.menu-divider { list-style: none; height: 1px; margin: 8px 18px; background: rgba(255, 255, 255, 0.14); }
.menu :deep(.el-menu-item.is-active) { background: rgba(107, 140, 245, 0.22); }
.aside-foot { padding: 12px 18px; font-size: 12px; line-height: 2; color: #8fa3bb; border-top: 1px solid rgba(255, 255, 255, 0.08); }
.assistant-btn { position: fixed; right: 28px; bottom: 28px; z-index: 10; box-shadow: 0 6px 18px rgba(107, 140, 245, 0.22); }
/* 手机端保留窄图标栏作为路由入口，避免固定 208px 侧栏挤压页面内容。 */
@media (max-width: 760px) {
  .aside { width: 56px !important; flex: 0 0 56px; }
  .brand { padding: 16px 0 12px; text-align: center; }
  .brand-name { font-size: 0; letter-spacing: 0; }
  .brand-name::before { content: '罗盘'; color: #fff; font-size: 14px; font-weight: 700; }
  .brand :deep(.help-tip) { display: none; }
  .menu :deep(.el-menu-item) { justify-content: center; padding: 0 !important; }
  .menu :deep(.el-menu-item .el-icon) { margin-right: 0; }
  .menu :deep(.el-menu-item span) { display: none; }
  .menu-divider { margin: 8px 10px; }
  .aside-foot { display: none; }
  .assistant-btn { right: 14px; bottom: 14px; }
}

.brand-emblem { width:36px;height:36px;background:#a5b7ff;color:#18294c;border-radius:10px;display:grid;place-items:center;font-size:25px;margin-bottom:16px; }
.brand-caption{color:#7b8ba9;font-size:9px;letter-spacing:2px;margin-top:8px}
.workspace-label{padding:21px 18px 18px;font-size:12px;color:#d3dcf1;line-height:1.9}
.workspace-label span{color:#7688a7;font-size:10px}
.menu :deep(.el-menu-item){margin:4px 11px;border-radius:8px;height:45px;font-size:13px}
@media(max-width:760px){.brand-emblem,.brand-caption,.workspace-label{display:none}.menu :deep(.el-menu-item){margin:5px 4px}}
.demo-ribbon{background:#edf0fa;border-bottom:1px solid #e0e5f3;padding:9px 32px;font-size:10px;color:#8592ad;line-height:1.8}.demo-ribbon span{color:#566fbc;margin-right:12px}@media(max-width:760px){.demo-ribbon{padding:8px 16px;font-size:9px}}
</style>
