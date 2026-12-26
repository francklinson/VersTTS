<script setup lang="ts">
/**
 * 任务列表：SSE 实时刷新 + 10s 兜底轮询。
 * 功能：状态筛选、模型筛选、取消/重试/删除、队列统计。
 * 契约对齐 backend/routers/task_handlers.py 的 TaskInfo / QueueStatusResponse。
 */
import { ref, onMounted, onBeforeUnmount, computed } from 'vue'
import AppShell from '@/components/AppShell.vue'
import AudioPlayer from '@/components/AudioPlayer.vue'
import { apiFetch } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { engines } from '@/engines'

interface TaskInfo {
  task_id: string
  model: string
  mode: string
  text: string
  status: string
  created_at: string
  audio_url?: string | null
  error_message?: string | null
  progress: number
  batch_total: number
  batch_completed: number
  batch_results?: { url: string; filename?: string }[] | null
  speaker_name?: string | null
  is_mine: boolean
  owner_ip?: string | null
  instruct_prompt?: string | null
  execution_time_seconds?: number | null
}

interface QueueStatus {
  pending_count: number
  processing_count: number
  total_tasks: number
  is_running: boolean
  max_workers: number
}

const auth = useAuthStore()
const tasks = ref<TaskInfo[]>([])
const queueStatus = ref<QueueStatus | null>(null)
const statusCounts = ref<Record<string, number>>({})
const loading = ref(true)
const filterStatus = ref('')
const filterModel = ref('')
const filterMine = ref(false)
/** 每页条数（与旧版前端一致） */
const PAGE_SIZE = 50
const page = ref(1)
/** 符合当前筛选条件的任务总数（分页前，来自后端 total 字段） */
const total = ref(0)
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / PAGE_SIZE)))

/* ============ 试听弹窗 ============ */
/** 当前弹窗展示的任务 */
const detailTask = ref<TaskInfo | null>(null)
/** 本人任务可拉取的附加元数据（duration/truncated 等，来自 /status 接口 result_meta） */
const detailMeta = ref<Record<string, unknown>>({})
const detailLoading = ref(false)
/** 当前正在播放的 AudioPlayer 实例，保证同一时刻只播一个 */
let currentPlaying: { pause: () => void } | null = null

/** AudioPlayer @play 事件回调：暂停上一个正在播的 */
function pauseOthers(player: unknown) {
  const p = player as { pause: () => void } | null
  if (!p) return
  if (currentPlaying && currentPlaying !== p) currentPlaying.pause()
  currentPlaying = p
}

interface AudioItem {
  url: string
  filename: string
}

/** 弹窗内要展示的音频清单：批量取 batch_results，单条取 audio_url */
const detailAudios = computed<AudioItem[]>(() => {
  const t = detailTask.value
  if (!t) return []
  if (t.batch_results && t.batch_results.length > 0) {
    return t.batch_results.map((b) => ({ url: b.url, filename: b.filename || b.url.split('/').pop() || '' }))
  }
  if (t.audio_url) {
    return [{ url: t.audio_url, filename: t.audio_url.split('/').pop() || '' }]
  }
  return []
})

async function openDetail(task: TaskInfo) {
  detailTask.value = task
  detailMeta.value = {}
  // 他人任务 /status 会 403，只有本人任务才拉取附加元数据
  if (task.is_mine) {
    detailLoading.value = true
    try {
      const resp = await apiFetch(`/tasks/${task.task_id}/status`)
      const data = await resp.json()
      if (data.success && data.result_meta) detailMeta.value = data.result_meta
    } catch (e) {
      // 元数据是锦上添花，失败不影响试听
      console.warn('[tasks] 拉取任务元数据失败:', e instanceof Error ? e.message : e)
    } finally {
      detailLoading.value = false
    }
  }
}

function closeDetail() {
  currentPlaying?.pause()
  currentPlaying = null
  detailTask.value = null
  detailMeta.value = {}
}

/** 从 /audio/xxx.wav 提取文件名 */
function audioFilename(url: string): string {
  return url.split('/').pop() || 'audio.wav'
}

/** 批量任务一键下载所有分段（逐个触发浏览器下载） */
function downloadAll(t: TaskInfo) {
  const items = t.batch_results || []
  items.forEach((b, i) => {
    setTimeout(() => {
      const a = document.createElement('a')
      a.href = b.url
      a.download = b.filename || audioFilename(b.url)
      document.body.appendChild(a)
      a.click()
      a.remove()
    }, i * 400) // 间隔触发，避免浏览器拦截多文件下载
  })
}

function fmtMetaKey(k: string): string {
  const MAP: Record<string, string> = {
    duration: '时长',
    truncated: '已截断',
    sample_rate: '采样率',
    gen_text: '生成文本',
  }
  return MAP[k] || k
}

function fmtMetaValue(k: string, v: unknown): string {
  if (typeof v === 'number') return k === 'duration' ? `${v.toFixed(2)}s` : String(v)
  if (typeof v === 'boolean') return v ? '是' : '否'
  return String(v)
}

let sse: EventSource | null = null
let pollTimer: ReturnType<typeof setInterval> | null = null

async function loadTasks() {
  try {
    // 当前页超出总页数（如删除/筛选后）时回退到最后一页
    if (page.value > totalPages.value) page.value = totalPages.value
    const params = new URLSearchParams({
      limit: String(PAGE_SIZE),
      offset: String((page.value - 1) * PAGE_SIZE),
    })
    if (filterStatus.value) params.set('status', filterStatus.value)
    if (filterModel.value) params.set('model', filterModel.value)
    if (filterMine.value) params.set('mine', 'true')
    const resp = await apiFetch(`/tasks/list?${params}`)
    const data = await resp.json()
    if (data.success) {
      tasks.value = data.tasks
      statusCounts.value = data.status_counts || {}
      total.value = data.total ?? data.tasks.length
    }
  } catch (e) {
    // 兜底轮询会重试；持续失败（路由故障等）留控制台痕迹
    console.warn('[tasks] 加载任务列表失败:', e instanceof Error ? e.message : e)
  } finally {
    loading.value = false
  }
}

/** 筛选条件变化：回到第 1 页再加载 */
function onFilterChange() {
  page.value = 1
  loadTasks()
}

function goToPage(p: number) {
  if (p < 1 || p > totalPages.value || p === page.value) return
  page.value = p
  loadTasks()
}

async function loadQueueStatus() {
  try {
    const resp = await apiFetch('/tasks/queue/status')
    queueStatus.value = await resp.json()
  } catch (e) {
    // 忽略但留痕（非 2xx 已由 apiFetch 统一 warn，此处覆盖网络层异常）
    console.warn('[tasks] 加载队列状态失败:', e instanceof Error ? e.message : e)
  }
}

function refresh() {
  loadTasks()
  loadQueueStatus()
}

/** SSE：任务状态变更时轻量刷新；断连由兜底轮询兜住 */
function ensureSse() {
  const qs = auth.token ? `?token=${encodeURIComponent(auth.token)}` : ''
  sse = new EventSource(`/tasks/events${qs}`)
  sse.addEventListener('task_update', () => {
    // 防抖：批量完成时避免风暴
    clearTimeout((ensureSse as unknown as { _t?: ReturnType<typeof setTimeout> })._t)
    ;(ensureSse as unknown as { _t?: ReturnType<typeof setTimeout> })._t = setTimeout(loadTasks, 500)
  })
  sse.onerror = () => {
    // EventSource 自动重连
  }
}

async function cancelTask(task: TaskInfo) {
  if (!confirm(`取消任务 ${task.task_id.slice(0, 8)}？`)) return
  try {
    await apiFetch(`/tasks/${task.task_id}/cancel`, { method: 'POST' })
    loadTasks()
  } catch (e) {
    // 401 已由 apiFetch 处理；其余失败必须告知用户（操作无任何反馈像"没点到"）
    alert('取消任务失败: ' + (e instanceof Error ? e.message : String(e)))
  }
}

async function retryTask(task: TaskInfo) {
  try {
    await apiFetch(`/tasks/${task.task_id}/retry`, { method: 'POST' })
    loadTasks()
  } catch (e) {
    alert('重试任务失败: ' + (e instanceof Error ? e.message : String(e)))
  }
}

/**
 * 单条删除按钮显隐，与后端 delete_task 权限规则对齐：
 * - 失败类终态（failed/cancelled/retried）：任何人可删
 * - 其他状态：仅本人或管理员
 * - 执行中不可删（后端会拒绝）
 */
function canDelete(t: TaskInfo): boolean {
  const failedFinal = t.status === 'failed' || t.status === 'cancelled'
  return t.status !== 'processing' && (auth.isAdmin || t.is_mine || failedFinal)
}

async function deleteTask(task: TaskInfo) {
  if (!confirm(`删除任务 ${task.task_id.slice(0, 8)}？\n任务记录和音频文件将一并删除，不可恢复。`)) return
  try {
    await apiFetch(`/tasks/${task.task_id}`, { method: 'DELETE' })
    loadTasks()
    loadQueueStatus()
  } catch (e) {
    alert('删除任务失败: ' + (e instanceof Error ? e.message : String(e)))
  }
}

/** 批量清理失败类终态任务（失败/已取消/已重试），任何登录用户可用 */
async function cleanupFailed() {
  if (!confirm('清理所有失败/已取消/已重试的任务（含音频文件）？')) return
  try {
    const resp = await apiFetch('/tasks/batch/cleanup-failed', { method: 'DELETE' })
    const data = await resp.json()
    alert(data.message || '清理完成')
    refresh()
  } catch (e) {
    alert('清理失败: ' + (e instanceof Error ? e.message : String(e)))
  }
}

/** 管理员：清理指定天数前的全部任务（含音频文件） */
async function adminCleanupOld(days = 7) {
  if (!confirm(`清理 ${days} 天前的所有任务记录及音频文件？此操作影响所有用户，不可恢复。`)) return
  try {
    const resp = await apiFetch(`/tasks/cleanup?days=${days}`, { method: 'DELETE' })
    const data = await resp.json()
    alert(data.message || '清理完成')
    refresh()
  } catch (e) {
    alert('清理失败: ' + (e instanceof Error ? e.message : String(e)))
  }
}

/** 引擎显示名：注册表优先，未注册的 key 原样展示 */
const ENGINE_NAMES: Record<string, string> = Object.fromEntries(
  engines.map((e) => [e.key, e.name]),
)

function engineName(key: string): string {
  return ENGINE_NAMES[key] || key
}

const models = computed(() => [...new Set(tasks.value.map((t) => t.model))])

/** 状态元数据：中文标签 + 色系 */
const STATUS_META: Record<string, { label: string; tone: 'ok' | 'err' | 'run' | 'wait' }> = {
  pending: { label: '等待中', tone: 'wait' },
  processing: { label: '执行中', tone: 'run' },
  completed: { label: '已完成', tone: 'ok' },
  failed: { label: '失败', tone: 'err' },
  cancelled: { label: '已取消', tone: 'err' },
}

function statusMeta(s: string) {
  return STATUS_META[s] || { label: s, tone: 'wait' as const }
}

/** 统计卡片数据（含筛选无关的全局计数） */
/** 后端 status_counts 可能含 queued/retried 旧键，等待中取两键之和 */
const pendingCount = computed(
  () => (statusCounts.value.pending ?? 0) + (statusCounts.value.queued ?? 0),
)

/** 失败类终态数量（含后端可能仍使用的 retried 旧键），用于显隐批量清理按钮 */
const failedFinalCount = computed(
  () =>
    (statusCounts.value.failed ?? 0) +
    (statusCounts.value.cancelled ?? 0) +
    (statusCounts.value.retried ?? 0),
)

const statCards = computed(() => [
  { key: 'pending', label: '等待中', value: pendingCount.value, tone: 'wait', icon: '⏳' },
  { key: 'processing', label: '执行中', value: statusCounts.value.processing ?? 0, tone: 'run', icon: '⚡' },
  { key: 'completed', label: '已完成', value: statusCounts.value.completed ?? 0, tone: 'ok', icon: '✓' },
  { key: 'failed', label: '失败', value: (statusCounts.value.failed ?? 0) + (statusCounts.value.cancelled ?? 0), tone: 'err', icon: '✕' },
])

/** 筛选胶囊（带计数） */
const statusPills = computed(() => [
  { value: '', label: '全部', count: queueStatus.value?.total_tasks ?? 0 },
  { value: 'pending', label: '等待中', count: pendingCount.value },
  { value: 'processing', label: '执行中', count: statusCounts.value.processing ?? 0 },
  { value: 'completed', label: '已完成', count: statusCounts.value.completed ?? 0 },
  { value: 'failed', label: '失败', count: statusCounts.value.failed ?? 0 },
  { value: 'cancelled', label: '已取消', count: statusCounts.value.cancelled ?? 0 },
])

function fmtTime(iso: string): string {
  try {
    return new Date(iso).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return iso
  }
}

/** 相对时间（列表主展示），如 "3 分钟前" */
function fmtRelative(iso: string): string {
  try {
    const diff = Date.now() - new Date(iso).getTime()
    if (diff < 60_000) return '刚刚'
    if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`
    if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)} 小时前`
    return `${Math.floor(diff / 86_400_000)} 天前`
  } catch {
    return iso
  }
}

onMounted(() => {
  refresh()
  ensureSse()
  pollTimer = setInterval(refresh, 10000)
})

onBeforeUnmount(() => {
  if (sse) sse.close()
  if (pollTimer) clearInterval(pollTimer)
})
</script>

<template>
  <AppShell>
    <header class="page-header fade-slide-up">
      <h1><span class="gradient-text">任务列表</span></h1>
      <p>
        SSE 实时刷新 · 兜底轮询 10s
        <span v-if="queueStatus" class="live-dot" :class="{ off: !queueStatus.is_running }">
          {{ queueStatus.is_running ? '队列运行中' : '队列已停止' }}
        </span>
      </p>
    </header>

    <!-- 统计卡片 -->
    <div class="stats-grid fade-slide-up">
      <div
        v-for="c in statCards"
        :key="c.key"
        class="stat-card glass-card"
        :class="c.tone"
      >
        <span class="stat-icon">{{ c.icon }}</span>
        <div class="stat-body">
          <span class="stat-value">{{ c.value }}</span>
          <span class="stat-label">{{ c.label }}</span>
        </div>
      </div>
    </div>

    <!-- 筛选区 -->
    <div class="filter-bar fade-slide-up">
      <div class="pills">
        <button
          v-for="p in statusPills"
          :key="p.value"
          class="pill"
          :class="{ active: filterStatus === p.value }"
          @click="filterStatus = p.value; onFilterChange()"
        >
          {{ p.label }}
          <span class="pill-count">{{ p.count }}</span>
        </button>
      </div>
      <select v-model="filterModel" class="model-select" @change="onFilterChange">
        <option value="">全部引擎</option>
        <option v-for="m in models" :key="m" :value="m">{{ engineName(m) }}</option>
      </select>
      <label class="mine-toggle">
        <input type="checkbox" v-model="filterMine" @change="onFilterChange" />
        仅我的任务
      </label>
      <div class="batch-actions">
        <button
          v-if="failedFinalCount > 0"
          class="act warn"
          title="清理所有失败/已取消/已重试的任务（含音频文件）"
          @click="cleanupFailed"
        >
          🗑 清理失败任务 ({{ failedFinalCount }})
        </button>
        <button
          v-if="auth.isAdmin"
          class="act warn"
          title="清理 7 天前的所有任务记录及音频（影响所有用户）"
          @click="adminCleanupOld(7)"
        >
          🗑 清理7天前任务
        </button>
      </div>
    </div>

    <!-- 主体 -->
    <div v-if="loading && !tasks.length" class="empty glass-card">
      <span class="spinner"></span>
      <p>正在加载任务…</p>
    </div>
    <div v-else-if="!tasks.length" class="empty glass-card">
      <div class="empty-icon">🗂️</div>
      <p class="empty-title">暂无任务</p>
      <p class="empty-sub">去首页或引擎页提交一个生成任务吧</p>
    </div>

    <div v-else class="table-wrap glass-card fade-slide-up">
      <table class="tasks-table">
        <thead>
          <tr>
            <th>状态</th>
            <th>引擎 / 模式</th>
            <th>文本内容</th>
            <th>提交人</th>
            <th>提交时间</th>
            <th>耗时</th>
            <th class="th-actions">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="t in tasks" :key="t.task_id" class="task-row" :class="statusMeta(t.status).tone">
            <td>
              <span class="status-badge" :class="statusMeta(t.status).tone">
                <span class="status-dot"></span>{{ statusMeta(t.status).label }}
              </span>
              <div v-if="t.status === 'processing' && t.batch_total > 1" class="batch-progress">
                <div class="batch-bar">
                  <div
                    class="batch-fill"
                    :style="{ width: `${Math.round((t.batch_completed / t.batch_total) * 100)}%` }"
                  ></div>
                </div>
                <span class="batch-num">{{ t.batch_completed }}/{{ t.batch_total }}</span>
              </div>
            </td>
            <td>
              <div class="engine-cell">
                <span class="engine-name">{{ engineName(t.model) }}</span>
                <span class="mode-tag">{{ t.mode }}</span>
              </div>
            </td>
            <td class="text-cell">
              <span class="text-clip" :title="t.text">{{ t.text }}</span>
              <div v-if="t.error_message" class="err-msg" :title="t.error_message">
                ⚠ {{ t.error_message }}
              </div>
            </td>
            <td>
              <span class="owner" :class="{ mine: t.is_mine }">
                {{ t.is_mine ? '★ 我' : (t.owner_ip || '他人') }}
              </span>
            </td>
            <td class="time-cell">
              <div class="time-main">{{ fmtRelative(t.created_at) }}</div>
              <div class="time-sub mono">{{ fmtTime(t.created_at) }}</div>
            </td>
            <td class="mono dur">
              {{ t.execution_time_seconds != null ? `${t.execution_time_seconds.toFixed(1)}s` : '—' }}
            </td>
            <td class="actions">
              <button
                v-if="t.status === 'completed' && (t.audio_url || (t.batch_results && t.batch_results.length))"
                class="act play"
                @click="openDetail(t)"
              >
                ▶ 试听
              </button>
              <a
                v-if="t.status === 'completed' && t.audio_url"
                class="act dl"
                :href="t.audio_url"
                :download="audioFilename(t.audio_url)"
                title="下载音频"
                >⬇ 下载</a
              >
              <button
                v-else-if="t.status === 'completed' && t.batch_results && t.batch_results.length"
                class="act dl"
                title="下载所有分段"
                @click="downloadAll(t)"
              >
                ⬇ 下载
              </button>
              <button
                v-if="t.is_mine && (t.status === 'pending' || t.status === 'processing')"
                class="act warn"
                @click="cancelTask(t)"
              >
                取消
              </button>
              <button
                v-if="t.is_mine && (t.status === 'failed' || t.status === 'cancelled')"
                class="act retry"
                @click="retryTask(t)"
              >
                ↻ 重试
              </button>
              <button
                v-if="canDelete(t)"
                class="act del"
                title="删除任务记录及音频文件，不可恢复"
                @click="deleteTask(t)"
              >
                🗑 删除
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 分页 -->
    <div v-if="total > PAGE_SIZE" class="pagination">
      <button class="page-btn" :disabled="page <= 1" @click="goToPage(page - 1)">‹ 上一页</button>
      <span class="page-info mono">
        第 {{ page }} / {{ totalPages }} 页 · 共 {{ total }} 条
      </span>
      <button class="page-btn" :disabled="page >= totalPages" @click="goToPage(page + 1)">下一页 ›</button>
    </div>

    <!-- 试听弹窗 -->
    <Teleport to="body">
      <Transition name="modal">
        <div v-if="detailTask" class="modal-mask" @click.self="closeDetail">
          <div class="modal glass-card">
            <header class="modal-header">
              <div class="modal-title">
                <span class="engine-name">{{ engineName(detailTask.model) }}</span>
                <span class="mode-tag">{{ detailTask.mode }}</span>
                <span class="audio-count" v-if="detailAudios.length > 1">
                  共 {{ detailAudios.length }} 段音频
                </span>
              </div>
              <div class="modal-actions">
                <button class="modal-close" @click="closeDetail">✕</button>
              </div>
            </header>

            <div class="modal-body">
              <p class="modal-text" :title="detailTask.text">{{ detailTask.text }}</p>

              <div v-if="detailLoading" class="meta-loading"><span class="spinner"></span></div>
              <dl v-else-if="Object.keys(detailMeta).length" class="meta-list">
                <template v-for="(v, k) in detailMeta" :key="k">
                  <dt>{{ fmtMetaKey(String(k)) }}</dt>
                  <dd>{{ fmtMetaValue(String(k), v) }}</dd>
                </template>
              </dl>

              <div v-if="detailAudios.length === 1" class="single-player">
                <AudioPlayer :src="detailAudios[0].url" @play="pauseOthers($event)" />
              </div>

              <ul v-else class="audio-list">
                <li v-for="(a, i) in detailAudios" :key="a.url" class="audio-item">
                  <span class="audio-idx">{{ String(i + 1).padStart(2, '0') }}</span>
                  <div class="audio-item-body">
                    <AudioPlayer compact :src="a.url" @play="pauseOthers($event)" />
                  </div>
                </li>
              </ul>
            </div>
          </div>
        </div>
      </Transition>
    </Teleport>
  </AppShell>
</template>

<style scoped>
.page-header h1 {
  font-size: 1.65rem;
  font-weight: 800;
  letter-spacing: 0.02em;
  margin-bottom: 4px;
}

.page-header p {
  color: var(--text-3);
  font-size: 0.86rem;
  margin-bottom: 20px;
  display: flex;
  align-items: center;
  gap: 12px;
}

/* 队列运行状态指示 */
.live-dot {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 0.78rem;
  padding: 3px 10px;
  border-radius: 20px;
  background: rgba(52, 211, 153, 0.12);
  color: var(--ok);
}
.live-dot::before {
  content: '';
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ok);
  animation: pulseGlow 1.8s ease-in-out infinite;
}
.live-dot.off {
  background: rgba(248, 113, 113, 0.12);
  color: var(--err);
}
.live-dot.off::before {
  background: var(--err);
  animation: none;
}

/* ============ 统计卡片 ============ */
.stats-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 14px;
  margin-bottom: 20px;
}

.stat-card {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 16px 18px;
  position: relative;
  overflow: hidden;
  transition: transform 0.25s ease, box-shadow 0.25s ease;
}
.stat-card::before {
  content: '';
  position: absolute;
  inset: 0 auto 0 0;
  width: 3px;
  border-radius: 3px 0 0 3px;
}
.stat-card.ok::before { background: var(--ok); box-shadow: 0 0 12px var(--ok); }
.stat-card.err::before { background: var(--err); box-shadow: 0 0 12px var(--err); }
.stat-card.run::before { background: var(--warn); box-shadow: 0 0 12px var(--warn); }
.stat-card.wait::before { background: var(--info); box-shadow: 0 0 12px var(--info); }
.stat-card:hover {
  transform: translateY(-2px);
  box-shadow: var(--shadow-card), 0 0 20px rgba(99, 102, 241, 0.15);
}

.stat-icon {
  font-size: 1.3rem;
  opacity: 0.85;
}

.stat-body {
  display: flex;
  flex-direction: column;
  line-height: 1.2;
}

.stat-value {
  font-size: 1.55rem;
  font-weight: 800;
  font-variant-numeric: tabular-nums;
}
.stat-card.ok .stat-value { color: var(--ok); }
.stat-card.err .stat-value { color: var(--err); }
.stat-card.run .stat-value { color: var(--warn); }
.stat-card.wait .stat-value { color: var(--info); }

.stat-label {
  font-size: 0.78rem;
  color: var(--text-3);
  margin-top: 2px;
}

/* ============ 筛选区 ============ */
.filter-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 16px;
}

.pills {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 7px 15px;
  border: 1px solid var(--border-mid);
  border-radius: 20px;
  background: rgba(var(--overlay-rgb), 0.03);
  color: var(--text-2);
  font-size: 0.85rem;
  cursor: pointer;
  transition: all 0.2s ease;
}
.pill:hover {
  border-color: rgba(99, 102, 241, 0.55);
  color: var(--text-1);
}
.pill.active {
  background: var(--accent-gradient);
  border-color: transparent;
  color: #fff;
  font-weight: 600;
  box-shadow: 0 2px 14px rgba(99, 102, 241, 0.4);
}
.pill-count {
  font-size: 0.74rem;
  padding: 1px 7px;
  border-radius: 10px;
  background: rgba(var(--overlay-rgb), 0.1);
  font-variant-numeric: tabular-nums;
}
.pill.active .pill-count {
  background: rgba(0, 0, 0, 0.25);
}

.model-select {
  width: auto;
  min-width: 150px;
  padding: 8px 32px 8px 14px;
  font-size: 0.85rem;
}

/* ============ 表格 ============ */
.table-wrap {
  overflow-x: auto;
  padding: 6px;
}

.tasks-table {
  width: 100%;
  border-collapse: collapse;
}

th,
td {
  padding: 13px 16px;
  text-align: left;
  font-size: 0.87rem;
  border-bottom: 1px solid var(--border-dim);
  vertical-align: middle;
}

th {
  color: var(--text-3);
  font-weight: 600;
  font-size: 0.78rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  white-space: nowrap;
}
th.th-actions {
  text-align: right;
}

tbody tr {
  transition: background 0.18s ease;
}
tbody tr:last-child td {
  border-bottom: none;
}
.task-row:hover {
  background: rgba(99, 102, 241, 0.07);
}
/* 行首状态色微光 */
.task-row td:first-child {
  position: relative;
}
.task-row.ok td:first-child { box-shadow: inset 2px 0 0 var(--ok); }
.task-row.err td:first-child { box-shadow: inset 2px 0 0 var(--err); }
.task-row.run td:first-child { box-shadow: inset 2px 0 0 var(--warn); }
.task-row.wait td:first-child { box-shadow: inset 2px 0 0 var(--info); }

/* 状态徽章 */
.status-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 12px;
  border-radius: 14px;
  font-size: 0.78rem;
  font-weight: 600;
  white-space: nowrap;
}
.status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
.status-badge.ok {
  background: rgba(52, 211, 153, 0.12);
  color: var(--ok);
}
.status-badge.err {
  background: rgba(248, 113, 113, 0.12);
  color: var(--err);
}
.status-badge.run {
  background: rgba(251, 191, 36, 0.12);
  color: var(--warn);
}
.status-badge.run .status-dot {
  animation: pulseGlow 1.4s ease-in-out infinite;
}
.status-badge.wait {
  background: rgba(34, 211, 238, 0.12);
  color: var(--info);
}

/* 批量进度条 */
.batch-progress {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}
.batch-bar {
  flex: 1;
  min-width: 60px;
  height: 4px;
  border-radius: 3px;
  background: rgba(var(--overlay-rgb), 0.08);
  overflow: hidden;
}
.batch-fill {
  height: 100%;
  border-radius: 3px;
  background: var(--accent-gradient);
  box-shadow: 0 0 8px rgba(99, 102, 241, 0.6);
  transition: width 0.4s ease;
}
.batch-num {
  font-size: 0.72rem;
  color: var(--text-3);
  font-variant-numeric: tabular-nums;
}

/* 引擎单元格 */
.engine-cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.engine-name {
  font-weight: 600;
  color: var(--text-1);
  white-space: nowrap;
}
.mode-tag {
  font-size: 0.72rem;
  color: var(--neon-3);
  background: rgba(34, 211, 238, 0.08);
  border: 1px solid rgba(34, 211, 238, 0.18);
  padding: 1px 8px;
  border-radius: 10px;
  width: fit-content;
  white-space: nowrap;
}

/* 文本单元格 */
.text-cell {
  max-width: 300px;
}
.text-clip {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-1);
}
.err-msg {
  margin-top: 3px;
  font-size: 0.74rem;
  color: var(--err);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  opacity: 0.85;
}

/* 提交人 */
.owner {
  font-size: 0.82rem;
  color: var(--text-3);
  white-space: nowrap;
}
.owner.mine {
  color: var(--neon-4);
  font-weight: 600;
}

/* 时间 */
.time-cell {
  white-space: nowrap;
}
.time-main {
  font-size: 0.85rem;
  color: var(--text-2);
}
.time-sub {
  font-size: 0.72rem;
  color: var(--text-3);
  margin-top: 1px;
}

.mono {
  font-family: 'JetBrains Mono', 'Fira Code', Consolas, monospace;
}

.dur {
  color: var(--text-3);
  font-size: 0.8rem;
  font-variant-numeric: tabular-nums;
}

/* 操作按钮 */
.actions {
  text-align: right;
  white-space: nowrap;
}

.act {
  display: inline-block;
  padding: 5px 13px;
  margin-left: 6px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  background: rgba(var(--overlay-rgb), 0.04);
  color: var(--text-2);
  font-size: 0.78rem;
  cursor: pointer;
  text-decoration: none;
  transition: all 0.2s ease;
}
.act:hover {
  border-color: rgba(99, 102, 241, 0.6);
  color: #fff;
  box-shadow: 0 0 12px rgba(99, 102, 241, 0.25);
}
.act.play {
  color: var(--ok);
  border-color: rgba(52, 211, 153, 0.35);
}
.act.play:hover {
  background: rgba(52, 211, 153, 0.12);
  border-color: var(--ok);
  box-shadow: 0 0 12px rgba(52, 211, 153, 0.3);
}
.act.warn {
  color: var(--warn);
  border-color: rgba(251, 191, 36, 0.35);
}
.act.warn:hover {
  background: rgba(251, 191, 36, 0.12);
  border-color: var(--warn);
  box-shadow: 0 0 12px rgba(251, 191, 36, 0.3);
}
.act.retry {
  color: var(--info);
  border-color: rgba(34, 211, 238, 0.35);
}
.act.retry:hover {
  background: rgba(34, 211, 238, 0.12);
  border-color: var(--info);
  box-shadow: 0 0 12px rgba(34, 211, 238, 0.3);
}
.act.dl {
  color: var(--ok);
  border-color: rgba(52, 211, 153, 0.35);
}
.act.dl:hover {
  background: rgba(52, 211, 153, 0.12);
  border-color: var(--ok);
  box-shadow: 0 0 12px rgba(52, 211, 153, 0.3);
}
.act.del {
  color: var(--err, #f87171);
  border-color: rgba(248, 113, 113, 0.35);
}
.act.del:hover {
  background: rgba(248, 113, 113, 0.12);
  border-color: var(--err, #f87171);
  box-shadow: 0 0 12px rgba(248, 113, 113, 0.3);
}

/* 筛选区批量操作 */
.batch-actions {
  display: flex;
  gap: 8px;
  margin-left: auto;
}
.batch-actions .act {
  margin-left: 0;
}

/* 仅我的任务开关 */
.mine-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 0.85rem;
  color: var(--text-2);
  cursor: pointer;
  user-select: none;
}
.mine-toggle input {
  accent-color: #6366f1;
  cursor: pointer;
}

/* ============ 分页 ============ */
.pagination {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 16px;
  margin-top: 14px;
}
.page-btn {
  padding: 6px 16px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  background: rgba(var(--overlay-rgb), 0.04);
  color: var(--text-2);
  font-size: 0.82rem;
  cursor: pointer;
  transition: all 0.2s ease;
}
.page-btn:hover:not(:disabled) {
  border-color: rgba(99, 102, 241, 0.6);
  color: #fff;
  box-shadow: 0 0 12px rgba(99, 102, 241, 0.25);
}
.page-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}
.page-info {
  font-size: 0.8rem;
  color: var(--text-3);
}

/* ============ 空态 ============ */
.empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  padding: 70px 20px;
  color: var(--text-3);
}
.empty-icon {
  font-size: 2.6rem;
  opacity: 0.6;
}
.empty-title {
  font-size: 1rem;
  color: var(--text-2);
  font-weight: 600;
}
.empty-sub {
  font-size: 0.84rem;
}

/* ============ 试听弹窗 ============ */
.modal-mask {
  position: fixed;
  inset: 0;
  z-index: 200;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: var(--modal-overlay);
  backdrop-filter: blur(6px);
  -webkit-backdrop-filter: blur(6px);
}

.modal {
  width: 100%;
  max-width: 640px;
  max-height: min(80vh, 720px);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: var(--bg-2);
}

.modal-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 20px;
  border-bottom: 1px solid var(--border-dim);
}

.modal-title {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.audio-count {
  font-size: 0.76rem;
  color: var(--text-3);
  padding: 2px 10px;
  border-radius: 10px;
  background: rgba(var(--overlay-rgb), 0.05);
}

.modal-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.modal-close {
  width: 32px;
  height: 32px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  background: transparent;
  color: var(--text-2);
  font-size: 0.9rem;
  cursor: pointer;
  transition: all 0.2s ease;
}
.modal-close:hover {
  color: var(--err);
  border-color: rgba(248, 113, 113, 0.5);
  background: rgba(248, 113, 113, 0.1);
}

.modal-body {
  padding: 18px 20px;
  overflow-y: auto;
}

.modal-text {
  font-size: 0.92rem;
  color: var(--text-1);
  line-height: 1.6;
  margin-bottom: 14px;
  word-break: break-all;
}

.meta-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  margin-bottom: 14px;
  padding: 10px 14px;
  border-radius: 10px;
  background: rgba(var(--overlay-rgb), 0.03);
  font-size: 0.78rem;
}
.meta-list dt {
  display: inline;
  color: var(--text-3);
}
.meta-list dd {
  display: inline;
  color: var(--neon-3);
  font-variant-numeric: tabular-nums;
}
.meta-loading {
  display: flex;
  justify-content: center;
  padding: 8px 0 14px;
}

/* 单条：大播放器 */
.single-player audio {
  width: 100%;
}

/* 批量：分段列表 */
.audio-list {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.audio-item {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 10px 14px;
  border: 1px solid var(--border-dim);
  border-radius: 12px;
  background: rgba(var(--overlay-rgb), 0.02);
  transition: border-color 0.2s ease, background 0.2s ease;
}
.audio-item:hover {
  border-color: rgba(99, 102, 241, 0.4);
  background: rgba(99, 102, 241, 0.05);
}

.audio-idx {
  flex-shrink: 0;
  font-family: 'JetBrains Mono', 'Fira Code', Consolas, monospace;
  font-size: 1.05rem;
  font-weight: 700;
  color: var(--neon-1);
  opacity: 0.75;
  font-variant-numeric: tabular-nums;
}

.audio-item-body {
  flex: 1;
  min-width: 0;
}
.audio-item-body audio {
  width: 100%;
  height: 36px;
}

/* 弹窗过渡 */
.modal-enter-active,
.modal-leave-active {
  transition: opacity 0.22s ease;
}
.modal-enter-active .modal,
.modal-leave-active .modal {
  transition: transform 0.22s ease;
}
.modal-enter-from,
.modal-leave-to {
  opacity: 0;
}
.modal-enter-from .modal,
.modal-leave-to .modal {
  transform: translateY(16px) scale(0.97);
}

@media (max-width: 720px) {
  .filter-bar {
    flex-direction: column;
    align-items: stretch;
  }
  .model-select {
    width: 100%;
  }
  .batch-actions {
    margin-left: 0;
    justify-content: flex-end;
  }
  .text-cell {
    max-width: 160px;
  }
}
</style>
