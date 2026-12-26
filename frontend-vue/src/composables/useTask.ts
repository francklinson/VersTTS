/**
 * 任务订阅：SSE 实时通知（/tasks/events）+ 5s 兜底轮询，全局共享一条 EventSource。
 * 对齐旧版 common.js 的 subscribeTask，语义与幂等去重逻辑一致。
 */
import { onBeforeUnmount, watch } from 'vue'
import { useAuthStore } from '@/stores/auth'

export interface TaskData {
  task_id?: string
  status?: string
  audio_url?: string
  batch_results?: unknown[]
  error_message?: string
  result?: { audio_url?: string }
  [key: string]: unknown
}

export interface TaskCallbacks {
  onCompleted?: (data: TaskData) => void
  onFailed?: (data: TaskData) => void
  onProcessing?: (data: TaskData) => void
  onQueued?: (data: TaskData) => void
  onError?: (msg: string) => void
}

let eventSource: EventSource | null = null
const subscribers = new Map<string, TaskCallbacks>()
const pollTimers = new Map<string, ReturnType<typeof setInterval>>()
const handledTerminals = new Set<string>()

function ensureEventStream() {
  if (eventSource) return
  const auth = useAuthStore()
  // EventSource 无法自定义 Authorization 头，JWT 拼入 URL ?token=
  // （后端已将 ?token= 回退限制为仅 /tasks/events 等流式路径）
  const qs = auth.token ? `?token=${encodeURIComponent(auth.token)}` : ''
  eventSource = new EventSource(`/tasks/events${qs}`)
  eventSource.addEventListener('task_update', (e) => {
    try {
      dispatchTaskEvent(JSON.parse(e.data))
    } catch (err) {
      console.error('[SSE] 解析任务事件失败:', err)
    }
  })
  eventSource.onerror = () => {
    // EventSource 自动重连，兜底轮询保持运行
    console.warn('[SSE] 任务事件流断开，自动重连中')
  }
}

/** 终态幂等：返回 true 表示该终态已处理过 */
function finalizeTask(taskId: string): boolean {
  if (handledTerminals.has(taskId)) return true
  handledTerminals.add(taskId)
  const timer = pollTimers.get(taskId)
  if (timer) {
    clearInterval(timer)
    pollTimers.delete(taskId)
  }
  return false
}

function handleStatus(taskId: string, status: string, data: TaskData, cb: TaskCallbacks) {
  if (status === 'completed') {
    if (!finalizeTask(taskId)) cb.onCompleted?.(data)
  } else if (status === 'failed' || status === 'cancelled') {
    if (!finalizeTask(taskId)) cb.onFailed?.(data)
  } else if (status === 'processing' || status === 'progress') {
    cb.onProcessing?.(data)
  } else {
    cb.onQueued?.(data)
  }
}

function dispatchTaskEvent(evt: { task_id: string; event: string; data?: TaskData }) {
  const cb = subscribers.get(evt.task_id)
  if (!cb) return
  handleStatus(evt.task_id, evt.event, evt.data || {}, cb)
}

async function pollTaskOnce(taskId: string) {
  const cb = subscribers.get(taskId)
  if (!cb) return
  try {
    const resp = await fetch(`/tasks/${taskId}/status`, {
      headers: useAuthStore().token
        ? { Authorization: `Bearer ${useAuthStore().token}` }
        : {},
    })
    if (!resp.ok) {
      cb.onError?.(`HTTP ${resp.status}`)
      return
    }
    const data = await resp.json()
    if (!data.success) return
    handleStatus(taskId, data.status, data, cb)
  } catch (e) {
    // 网络抖动忽略；SSE 与下次轮询会重试。但持续失败（如路由 404）
    // 会让任务永远卡在"已提交"，需留控制台痕迹
    console.warn(`[task] 轮询 ${taskId} 状态失败:`, e instanceof Error ? e.message : e)
  }
}

export function subscribeTask(taskId: string, callbacks: TaskCallbacks) {
  if (subscribers.has(taskId)) {
    console.warn(`[SSE] taskId ${taskId} 已订阅，覆盖旧回调`)
  }
  subscribers.set(taskId, callbacks)
  ensureEventStream()
  pollTaskOnce(taskId) // 立即拉一次，UI 快速反映已存在状态
  if (!pollTimers.has(taskId)) {
    pollTimers.set(taskId, setInterval(() => pollTaskOnce(taskId), 5000))
  }
}

export function unsubscribeTask(taskId: string) {
  subscribers.delete(taskId)
  handledTerminals.delete(taskId)
  const timer = pollTimers.get(taskId)
  if (timer) {
    clearInterval(timer)
    pollTimers.delete(taskId)
  }
  if (subscribers.size === 0 && eventSource) {
    eventSource.close()
    eventSource = null
  }
}

/** 组件作用域订阅：组件卸载自动清理 */
export function useTaskSubscription(taskId: () => string | null, callbacks: TaskCallbacks) {
  let currentId: string | null = null
  const apply = () => {
    const id = taskId()
    if (id === currentId) return
    if (currentId) unsubscribeTask(currentId)
    currentId = id
    if (id) subscribeTask(id, callbacks)
  }
  // 必须用 Vue 响应式 watch：taskId 由 submit() 在提交成功后才赋值，
  // 普通 setup 期一次性调用只会拿到 null，之后永远不订阅（结果页卡在"已提交"）
  watch(taskId, apply)
  apply() // setup 时已有任务（如恢复场景）立即订阅
  onBeforeUnmount(() => {
    if (currentId) unsubscribeTask(currentId)
  })
  return { refresh: apply }
}
