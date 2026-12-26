/**
 * 生成任务栈：支持并行提交——上一个任务未完成也能立刻提交下一个（后端本就是队列）。
 * 每次提交 push 一条独立跟踪记录，结果按栈展示（新的在前，可逐条关闭）。
 * 按钮仅在 POST 提交往返期间置忙（submitting），不阻塞整个生成周期。
 */
import { reactive, ref, onBeforeUnmount } from 'vue'
// 注意：pushTask 必须把任务对象包成 reactive 再入栈——订阅回调闭包持有的是这个
// 引用，若存原始对象，回调直接改 raw 对象不经过 proxy 陷阱，UI 永远不更新
// （曾表现为批量完成后仍卡在"⏳ 已提交"）。
import { apiFetch } from '@/api/client'
import { subscribeTask, unsubscribeTask } from '@/composables/useTask'
import { useToastStore } from '@/stores/toast'

export type TaskStatusType = 'queued' | 'processing' | 'success' | 'error'

export interface StackBatchItem {
  url: string
  filename: string
}

export interface StackTask {
  taskId: string | null
  statusType: TaskStatusType
  statusText: string
  audioUrl: string | null
  /** 批量结果明细（batch_results 数组），单条任务为空 */
  batchItems: StackBatchItem[]
  /** 批量结果的勾选集合（filename） */
  batchSelected: Set<string>
}

function resolveAudioUrl(data: Record<string, unknown>): string | null {
  const direct = data.audio_url as string | undefined
  const nested = (data.result as { audio_url?: string } | undefined)?.audio_url
  return direct || nested || null
}

export function useTaskStack() {
  const toast = useToastStore()
  /** 结果栈，新任务插到最前 */
  const tasks = reactive<StackTask[]>([])
  /** 仅 POST 提交往返期间为 true，不阻塞后续任务提交 */
  const submitting = ref(false)

  function pushTask(queuedText: string): StackTask {
    const t = reactive<StackTask>({
      taskId: null,
      statusType: 'queued',
      statusText: queuedText,
      audioUrl: null,
      batchItems: [],
      batchSelected: new Set(),
    })
    tasks.unshift(t)
    return t
  }

  function wire(t: StackTask, doneToast?: string, processingText?: string) {
    if (!t.taskId) return
    subscribeTask(t.taskId, {
      onCompleted: (d) => {
        const data = d as Record<string, unknown>
        const batch = (data.batch_results as { url?: string; filename?: string }[]) || []
        if (batch.length > 0) {
          t.batchItems = batch.map((b) => ({ url: b.url || '', filename: b.filename || '' }))
          t.batchSelected = new Set(t.batchItems.map((b) => b.filename))
          t.statusText = `✅ 批量生成完成，共 ${batch.length} 个音频`
        } else {
          t.audioUrl = resolveAudioUrl(data)
          t.statusText = t.audioUrl ? '✅ 生成完成！' : '✅ 任务已完成，但未返回音频地址'
          if (t.audioUrl && doneToast) toast.show(doneToast)
        }
        t.statusType = 'success'
      },
      onFailed: (d) => {
        const data = d as Record<string, unknown>
        t.statusType = 'error'
        t.statusText = `❌ 生成失败: ${data.error_result || data.error_message || '未知错误'}`
      },
      onProcessing: () => {
        t.statusType = 'processing'
        t.statusText = processingText ?? '🔧 正在生成，请稍候...'
      },
      onQueued: () => {
        t.statusType = 'queued'
        t.statusText = '⏳ 排队中，请稍候...'
      },
      onError: (msg) => {
        t.statusType = 'error'
        t.statusText = `❌ 获取任务状态失败：${msg}`
      },
    })
  }

  /** 提交一个任务并独立跟踪；提交失败不留栈。 */
  async function submitTask(
    fd: FormData,
    opts: { queuedText?: string; doneToast?: string; processingText?: string; endpoint?: string } = {}
  ) {
    const t = pushTask(opts.queuedText ?? '⏳ 任务已提交到队列...')
    submitting.value = true
    try {
      const resp = await apiFetch(opts.endpoint ?? '/tasks/submit', { method: 'POST', body: fd })
      const data = await resp.json()
      if (!data.success) throw new Error(data.message || data.detail || '提交失败')
      t.taskId = data.task_id
      const pos = data.queue_position != null ? ` (队列位置: ${data.queue_position + 1})` : ''
      toast.show(`已加入生成队列${pos}，生成完成后将自动显示结果...`)
      wire(t, opts.doneToast, opts.processingText)
    } catch (e) {
      const idx = tasks.indexOf(t)
      if (idx >= 0) tasks.splice(idx, 1)
      toast.show('提交任务失败: ' + (e instanceof Error ? e.message : String(e)), true)
    } finally {
      submitting.value = false
    }
  }

  /** 关闭一条结果（终态或排队中均可） */
  function dismiss(t: StackTask) {
    if (t.taskId) unsubscribeTask(t.taskId)
    const idx = tasks.indexOf(t)
    if (idx >= 0) tasks.splice(idx, 1)
  }

  onBeforeUnmount(() => {
    for (const t of tasks) {
      if (t.taskId) unsubscribeTask(t.taskId)
    }
  })

  return { tasks, submitting, submitTask, dismiss }
}
