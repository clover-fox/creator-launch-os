import { ElMessage } from 'element-plus'

async function request<T = any>(method: string, url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method,
    headers: body instanceof FormData ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : body instanceof FormData ? body : JSON.stringify(body),
  })
  if (!res.ok) {
    let msg = '请求失败，请重试。'
    try {
      const j = await res.json()
      const d = j.detail
      if (typeof d === 'string') msg = d
      else if (d?.message) {
        msg = d.errors?.length ? `${d.message}：${d.errors.join('；')}` : d.message
        if (res.status === 409 && d.code === 'need_confirm') return Promise.reject(new ReplacementRequired(msg))
      }
      else if (Array.isArray(d)) msg = '提交的数据格式不正确，请检查必填项和日期。'
    } catch {
      /* ignore */
    }
    ElMessage.error(msg)
    throw new Error(msg)
  }
  return res.json()
}

export class ReplacementRequired extends Error {}

export const api = {
  get: <T = any>(url: string) => request<T>('GET', url),
  post: <T = any>(url: string, body?: unknown) => request<T>('POST', url, body ?? {}),
  put: <T = any>(url: string, body?: unknown) => request<T>('PUT', url, body ?? {}),
  del: <T = any>(url: string) => request<T>('DELETE', url),
}

export type SseEvent = { type: string; [k: string]: any }

/** 以 POST 方式读取服务端事件流 */
export async function streamSse(url: string, body: unknown, onEvent: (e: SseEvent) => void): Promise<void> {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body ?? {}),
  })
  if (!res.ok || !res.body) {
    const text = await res.text()
    ElMessage.error(text || `${res.status}`)
    throw new Error(text)
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    let idx
    while ((idx = buf.indexOf('\n\n')) >= 0) {
      const chunk = buf.slice(0, idx)
      buf = buf.slice(idx + 2)
      const line = chunk.split('\n').find((l) => l.startsWith('data: '))
      if (!line) continue
      try {
        onEvent(JSON.parse(line.slice(6)))
      } catch {
        /* ignore */
      }
    }
  }
}
