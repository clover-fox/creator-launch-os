import { createRouter, createWebHistory } from 'vue-router'

export const routes = [
  // 导航分两组：判断和行动（act）、数据和说明（data），两组之间画一条细分隔线
  { path: '/', name: 'dashboard', component: () => import('./views/Dashboard.vue'), meta: { title: '增长驾驶舱', group: 'act' } },
  { path: '/opportunities', name: 'opportunities', component: () => import('./views/Opportunities.vue'), meta: { title: '达人机会池', group: 'act' } },
  { path: '/tasks', name: 'tasks', component: () => import('./views/Tasks.vue'), meta: { title: '行动清单', group: 'act' } },
  { path: '/analysis', name: 'analysis', component: () => import('./views/Analysis.vue'), meta: { title: '资源推演', group: 'act' } },
  { path: '/evidence', name: 'evidence', component: () => import('./views/Evidence.vue'), meta: { title: '证据台账', group: 'data' } },
  { path: '/data', name: 'data', component: () => import('./views/DataManage.vue'), meta: { title: '基础数据', group: 'data' } },
  { path: '/roadshow', name: 'roadshow', component: () => import('./views/Guide.vue'), meta: { title: '场景与方法', group: 'data' } },
]

// 旧页面「方案与场景」「第30天复盘」已合并为「方案分析」，旧链接跳过去
const redirects = [
  { path: '/plans', redirect: '/analysis' },
  { path: '/review', redirect: '/analysis' },
  { path: '/guide', redirect: '/roadshow' },
]

export const router = createRouter({ history: createWebHistory(), routes: [...routes, ...redirects] })
