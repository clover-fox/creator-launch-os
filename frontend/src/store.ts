import { reactive } from 'vue'
import { api } from './api'

export const store = reactive({
  segments: [] as any[],
  customers: [] as any[],
  actions: [] as any[],
  status: null as any,
  version: 0, // 数据变化计数，页面可据此刷新
})

export async function loadRefs() {
  const [segments, customers, actions, status] = await Promise.all([
    api.get('/api/data/segments'),
    api.get('/api/data/customers'),
    api.get('/api/data/actions'),
    api.get('/api/status'),
  ])
  Object.assign(store, { segments, customers, actions, status })
}

export function bump() {
  store.version++
}

export function segName(id: string) {
  return store.segments.find((s) => s.id === id)?.name ?? id
}
export function custName(id: string) {
  const c = store.customers.find((x) => x.id === id)
  return c ? `${c.id} ${c.name}` : id
}
export function actName(id: string) {
  const a = store.actions.find((x) => x.id === id)
  return a ? `${a.id} ${a.name}` : id
}
