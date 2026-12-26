<script setup lang="ts">
/**
 * 设备管理页（仅管理员）：主机资源 + 逐卡 GPU + 服务占用总览。
 * 契约对齐 backend/routers/system.py 的 /system/overview。
 * 10s 自动刷新，页面不可见时暂停。
 */
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import AppShell from '@/components/AppShell.vue'
import { apiFetch } from '@/api/client'
import { useToastStore } from '@/stores/toast'

interface GpuService {
  service_id: string
  model_loaded: boolean
  current_version?: string | null
  vram_used_mb: number
}

interface Gpu {
  gpu_id: string
  name: string
  total_gb: number
  used_gb: number
  free_gb: number
  project_vram_gb: number
  services: GpuService[]
}

interface ServiceRow {
  service_id: string
  host?: string | null
  port?: number | null
  gpu_id: string
  model_loaded: boolean
  current_version?: string | null
  vram_used_mb: number
  /** 距 idle 自动卸载剩余秒数；null = 未加载或信息不全 */
  unload_in?: number | null
  ram_mb: number
  pids: number[]
  heartbeat_age: number
  alive: boolean
}

interface Overview {
  host: {
    hostname: string
    cpu_percent: number
    cpu_count: number
    load_avg: number[]
    ram_total_gb: number
    ram_used_gb: number
    ram_percent: number
    swap_total_gb: number
    swap_used_gb: number
    disk_total_gb: number
    disk_used_gb: number
    disk_percent: number
    uptime_hours: number
    outputs: { path: string; file_count: number; total_size_gb: number; oldest_file_hours?: number | null }
  }
  gpus: Gpu[]
  services: ServiceRow[]
  task_running: number
  task_pending: number
  can_clear_models: boolean
  timestamp: number
}

const data = ref<Overview | null>(null)
const error = ref('')
const loading = ref(true)
const lastRefresh = ref<Date | null>(null)
let timer: ReturnType<typeof setInterval> | null = null
const toast = useToastStore()

// ============ 近期事件（日志卡片）============
interface LogEvent {
  time: string
  level: string
  category: string
  message: string
}
const events = ref<LogEvent[]>([])
const eventsTotal = ref(0)
const eventsLoading = ref(false)
const eventsError = ref('')
const eventsFilter = ref<'all' | 'crash' | 'unload' | 'task_error' | 'model' | 'startup'>('all')
let eventsTimer: ReturnType<typeof setInterval> | null = null

const EVENT_CATEGORIES: Record<string, { label: string; color: string }> = {
  startup: { label: '启动', color: '#34d399' },
  shutdown: { label: '关闭', color: '#94a3b8' },
  crash: { label: '崩溃', color: '#f87171' },
  unload: { label: '卸载/OOM', color: '#fb923c' },
  model: { label: '模型', color: '#22d3ee' },
  task_error: { label: '任务失败', color: '#f87171' },
  cleanup: { label: '清理', color: '#a78bfa' },
  verify_failed: { label: '校验未过', color: '#fbbf24' },
}

/** 分类过滤在前端做（后端一次返回全量，量小） */
const filteredEvents = computed(() => {
  const f = eventsFilter.value
  if (f === 'all') return events.value
  if (f === 'crash') return events.value.filter((e) => e.category === 'crash' || e.category === 'task_error')
  return events.value.filter((e) => e.category === f)
})

/** crash / task_error 是否存在 —— 顶部警示条 */
const hasRecentErrors = computed(
  () => events.value.some((e) => e.category === 'crash' || e.category === 'task_error'),
)

async function loadEvents() {
  eventsLoading.value = true
  try {
    const resp = await apiFetch('/system/events?limit=80')
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}))
      if (!events.value.length) eventsError.value = body.detail || `HTTP ${resp.status}`
      return
    }
    const body = (await resp.json()) as { events: LogEvent[]; total_scanned: number }
    events.value = body.events || []
    eventsTotal.value = body.total_scanned || 0
    eventsError.value = ''
  } catch (e) {
    if (!events.value.length) eventsError.value = String(e)
  } finally {
    eventsLoading.value = false
  }
}
/** 正在卸载中的服务 id 集合（按钮防重复点击） */
const unloading = ref(new Set<string>())

/** 管理员手动卸载：释放整卡显存（sovits 训练中等守卫会拒绝） */
async function unloadService(s: ServiceRow) {
  if (!window.confirm(`确认立即卸载 ${s.service_id}？将释放其占用的整卡显存（约 ${(s.vram_used_mb / 1024).toFixed(1)} GB）。`)) return
  unloading.value.add(s.service_id)
  try {
    const resp = await apiFetch('/system/service/unload', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ service_id: s.service_id }),
    })
    const body = await resp.json().catch(() => ({}))
    if (!resp.ok) throw new Error(body.detail || `HTTP ${resp.status}`)
    toast.show(`✅ ${s.service_id} 已卸载，显存已释放`)
    load() // 立即刷新
  } catch (e) {
    toast.show(`卸载失败: ${e instanceof Error ? e.message : String(e)}`, true)
  } finally {
    unloading.value.delete(s.service_id)
  }
}

/** 快照缓存 key：进入页面先渲染上次数据再后台刷新，避免只剩转圈 */
const SNAPSHOT_KEY = 'versTTS_device_snapshot'

function restoreSnapshot(): boolean {
  try {
    const raw = sessionStorage.getItem(SNAPSHOT_KEY)
    if (!raw) return false
    const parsed = JSON.parse(raw) as { data: Overview; savedAt: number }
    // 快照太旧（>10 分钟）不回放，避免误导（设备状态变化大）
    if (Date.now() - parsed.savedAt > 10 * 60 * 1000) {
      sessionStorage.removeItem(SNAPSHOT_KEY)
      return false
    }
    data.value = parsed.data
    loading.value = false
    return true
  } catch {
    return false
  }
}

function saveSnapshot() {
  if (!data.value) return
  try {
    sessionStorage.setItem(SNAPSHOT_KEY, JSON.stringify({ data: data.value, savedAt: Date.now() }))
  } catch {
    // 存储满等异常忽略，缓存只是锦上添花
  }
}

async function load() {
  try {
    const resp = await apiFetch('/system/overview')
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}))
      // 已有缓存数据时不清空页面，只在无数据时报错
      if (!data.value) error.value = body.detail || `HTTP ${resp.status}`
      return
    }
    data.value = await resp.json()
    error.value = ''
    lastRefresh.value = new Date()
    saveSnapshot()
  } catch (e) {
    if (!data.value) error.value = String(e)
  } finally {
    loading.value = false
  }
}

/** 自动卸载倒计时格式化：900s → 15m00s */
function fmtUnload(seconds: number): string {
  if (seconds <= 0) return '卸载中…'
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return m > 0 ? `${m}m${String(s).padStart(2, '0')}s` : `${s}s`
}

function fmtUptime(hours: number): string {
  if (!isFinite(hours)) return '—'
  const d = Math.floor(hours / 24)
  const h = Math.floor(hours % 24)
  return d > 0 ? `${d} 天 ${h} 小时` : `${h} 小时`
}

function pctColor(p: number): string {
  if (p >= 90) return 'var(--err)'
  if (p >= 70) return 'var(--warn)'
  return 'var(--ok)'
}

function gpuBarColor(p: number): string {
  if (p >= 90) return 'linear-gradient(90deg,#f87171,#fb923c)'
  if (p >= 70) return 'linear-gradient(90deg,#fbbf24,#f472b6)'
  return 'linear-gradient(90deg,#34d399,#22d3ee)'
}

/** 使用率分档着色 */
function vramPercent(g: Gpu): number {
  return g.total_gb ? Math.round((g.used_gb / g.total_gb) * 100) : 0
}

onMounted(() => {
  restoreSnapshot()
  load()
  loadEvents()
  timer = setInterval(() => {
    if (!document.hidden) load()
  }, 10000)
  eventsTimer = setInterval(() => {
    if (!document.hidden) loadEvents()
  }, 30000)
})

onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
  if (eventsTimer) clearInterval(eventsTimer)
})
</script>

<template>
  <AppShell>
    <header class="page-header fade-slide-up">
      <h1><span class="gradient-text">设备管理</span></h1>
      <p>
        主机资源 · GPU 显存 · 服务占用
        <span v-if="lastRefresh" class="refresh-hint">
          · 更新于 {{ lastRefresh.toLocaleTimeString('zh-CN', { hour12: false }) }}（10s 自动刷新）
        </span>
        <span v-else-if="loading && data" class="refresh-hint"> · 正在刷新最新数据…</span>
      </p>
    </header>

    <!-- 错误提示（非管理员 / 服务异常） -->
    <div v-if="error" class="empty glass-card">
      <div class="empty-icon">🔒</div>
      <p class="empty-title">无法加载设备信息</p>
      <p class="empty-sub">{{ error }}</p>
    </div>

    <template v-else-if="data">
      <!-- ============ 主机资源 ============ -->
      <section class="section fade-slide-up">
        <h2 class="section-title">🖥️ 主机资源</h2>
        <div class="host-grid">
          <div class="host-card glass-card">
            <div class="host-head">
              <span class="host-name mono">{{ data.host.hostname }}</span>
              <span class="uptime">已运行 {{ fmtUptime(data.host.uptime_hours) }}</span>
            </div>
            <div class="metric-list">
              <div class="metric">
                <div class="metric-row">
                  <span class="metric-label">CPU（{{ data.host.cpu_count }} 核）</span>
                  <span class="metric-value mono" :style="{ color: pctColor(data.host.cpu_percent) }">
                    {{ data.host.cpu_percent.toFixed(1) }}%
                  </span>
                </div>
                <div class="bar"><div class="bar-fill" :style="{ width: data.host.cpu_percent + '%', background: gpuBarColor(data.host.cpu_percent) }"></div></div>
                <div class="metric-sub">负载 {{ data.host.load_avg.join(' / ') }}</div>
              </div>
              <div class="metric">
                <div class="metric-row">
                  <span class="metric-label">内存</span>
                  <span class="metric-value mono" :style="{ color: pctColor(data.host.ram_percent) }">
                    {{ data.host.ram_used_gb }} / {{ data.host.ram_total_gb }} GB
                  </span>
                </div>
                <div class="bar"><div class="bar-fill" :style="{ width: data.host.ram_percent + '%', background: gpuBarColor(data.host.ram_percent) }"></div></div>
                <div class="metric-sub">Swap {{ data.host.swap_used_gb }} / {{ data.host.swap_total_gb }} GB</div>
              </div>
              <div class="metric">
                <div class="metric-row">
                  <span class="metric-label">磁盘</span>
                  <span class="metric-value mono" :style="{ color: pctColor(data.host.disk_percent) }">
                    {{ data.host.disk_used_gb }} / {{ data.host.disk_total_gb }} GB
                  </span>
                </div>
                <div class="bar"><div class="bar-fill" :style="{ width: data.host.disk_percent + '%', background: gpuBarColor(data.host.disk_percent) }"></div></div>
                <div class="metric-sub">
                  outputs/ 共 {{ data.host.outputs.file_count }} 个文件 · {{ data.host.outputs.total_size_gb }} GB
                </div>
              </div>
            </div>
          </div>

          <!-- 队列状态小卡 -->
          <div class="queue-card glass-card">
            <div class="q-stat">
              <span class="q-value run">{{ data.task_running }}</span>
              <span class="q-label">执行中任务</span>
            </div>
            <div class="q-stat">
              <span class="q-value wait">{{ data.task_pending }}</span>
              <span class="q-label">等待任务</span>
            </div>
            <div class="q-stat">
              <span
                class="q-badge"
                :class="data.can_clear_models ? 'ok' : 'err'"
                :title="data.can_clear_models
                  ? '当前没有执行中/等待中的任务，可以卸载已加载的模型释放显存'
                  : '有任务正在执行或排队中，为避免任务失败暂不允许清理'"
              >{{ data.can_clear_models ? '空闲可清理' : '任务运行中' }}</span>
              <span class="q-label">模型缓存状态</span>
            </div>
          </div>
        </div>
      </section>

      <!-- ============ GPU ============ -->
      <section class="section fade-slide-up">
        <h2 class="section-title">🎮 GPU 显存（{{ data.gpus.length }} 卡）</h2>
        <div class="gpu-grid">
          <div v-for="g in data.gpus" :key="g.gpu_id" class="gpu-card glass-card">
            <div class="gpu-head">
              <span class="gpu-id mono">GPU {{ g.gpu_id }}</span>
              <span class="gpu-name">{{ g.name }}</span>
              <span class="gpu-pct mono" :style="{ color: pctColor(vramPercent(g)) }">{{ vramPercent(g) }}%</span>
            </div>
            <div class="bar big">
              <div class="bar-fill" :style="{ width: vramPercent(g) + '%', background: gpuBarColor(vramPercent(g)) }"></div>
              <!-- 本项目占用标记 -->
              <div
                v-if="g.project_vram_gb > 0"
                class="project-marker"
                :style="{ width: (g.project_vram_gb / (g.total_gb || 1)) * 100 + '%' }"
                title="本项目服务占用"
              ></div>
            </div>
            <div class="gpu-nums mono">
              已用 <b>{{ g.used_gb }}</b> / {{ g.total_gb }} GB · 空闲 <b>{{ g.free_gb }}</b> GB
            </div>
            <div v-if="g.project_vram_gb > 0" class="gpu-project">
              本项目占用 <b class="mono">{{ g.project_vram_gb }}</b> GB
            </div>
            <ul v-if="g.services.length" class="gpu-svc-list">
              <li v-for="s in g.services" :key="s.service_id" class="gpu-svc">
                <span class="svc-dot" :class="{ on: s.model_loaded }"></span>
                <span class="svc-name">{{ s.service_id }}</span>
                <span v-if="s.vram_used_mb" class="svc-vram mono">{{ (s.vram_used_mb / 1024).toFixed(2) }} GB</span>
              </li>
            </ul>
            <div v-else class="gpu-svc-none">本项目无服务驻留此卡</div>
          </div>
        </div>
      </section>

      <!-- ============ 服务清单 ============ -->
      <section class="section fade-slide-up">
        <h2 class="section-title">⚙️ 服务占用</h2>
        <div class="table-wrap glass-card">
          <table class="svc-table">
            <thead>
              <tr>
                <th>服务</th>
                <th>地址</th>
                <th>GPU</th>
                <th>模型</th>
                <th>显存</th>
                <th>自动卸载</th>
                <th>内存 RSS</th>
                <th>PID</th>
                <th>心跳</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in data.services" :key="s.service_id" :class="{ dead: !s.alive }">
                <td class="svc-id">
                  <span class="svc-dot" :class="{ on: s.model_loaded }"></span>{{ s.service_id }}
                </td>
                <td class="mono dim">
                  {{ s.host && s.port ? `${s.host}:${s.port}` : '—' }}
                </td>
                <td>
                  <span class="gpu-chip mono">{{ ['unknown', '—'].includes(s.gpu_id) ? '?' : s.gpu_id }}</span>
                </td>
                <td>
                  <span v-if="s.model_loaded" class="tag loaded">已加载</span>
                  <span v-else class="tag idle">未加载</span>
                </td>
                <td class="mono" :class="{ hi: s.vram_used_mb > 0 }">
                  {{ s.vram_used_mb ? `${(s.vram_used_mb / 1024).toFixed(2)} GB` : '—' }}
                </td>
                <td class="mono dim">
                  <span v-if="s.model_loaded && s.unload_in != null" :class="{ 'unload-soon': s.unload_in < 120 }">
                    {{ fmtUnload(s.unload_in) }}
                  </span>
                  <span v-else>—</span>
                </td>
                <td class="mono" :class="{ hi: s.ram_mb > 0 }">
                  {{ s.ram_mb ? `${(s.ram_mb / 1024).toFixed(1)} GB` : '—' }}
                </td>
                <td class="mono dim">{{ s.pids.length ? s.pids.join(', ') : '—' }}</td>
                <td :class="{ stale: s.heartbeat_age > 120 }">
                  <span v-if="!s.pids.length && s.heartbeat_age > 120" class="tag dead-tag">离线</span>
                  <span v-else class="mono dim">{{ s.heartbeat_age }}s</span>
                </td>
                <td>
                  <button
                    v-if="s.model_loaded && s.service_id !== 'main（主服务）'"
                    class="btn-unload"
                    :disabled="unloading.has(s.service_id) || s.unload_in === 0"
                    :title="`立即卸载，释放约 ${(s.vram_used_mb / 1024).toFixed(1)} GB 显存`"
                    @click="unloadService(s)"
                  >
                    {{ unloading.has(s.service_id) ? '卸载中…' : '立即卸载' }}
                  </button>
                  <span v-else class="mono dim">—</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- ============ 近期事件 ============ -->
      <section class="section fade-slide-up">
        <h2 class="section-title">📜 近期事件</h2>
        <div v-if="eventsError" class="events-empty mono">{{ eventsError }}</div>
        <div v-else-if="!filteredEvents.length && !eventsLoading" class="events-empty">
          {{ eventsFilter === 'all' ? '近期无关键事件' : '该分类下无事件' }}
        </div>
        <div class="events-card glass-card" :class="{ alert: hasRecentErrors }">
          <div class="events-toolbar">
            <div class="events-filters">
              <button
                v-for="f in (['all', 'crash', 'unload', 'model', 'task_error', 'startup'] as const)"
                :key="f"
                class="chip"
                :class="{ active: eventsFilter === f }"
                @click="eventsFilter = f"
              >
                {{ { all: '全部', crash: '崩溃/失败', unload: '卸载/OOM', model: '模型加载', task_error: '任务失败', startup: '启动/关闭' }[f] }}
              </button>
            </div>
            <span class="events-meta dim mono">
              {{ eventsLoading ? '刷新中…' : `扫描 ${eventsTotal} 行日志 · 30s 自动刷新` }}
            </span>
          </div>
          <div class="events-scroll" :class="{ refreshing: eventsLoading }">
            <div v-for="(ev, i) in filteredEvents" :key="`${ev.time}-${i}`" class="event-row">
              <span class="event-time mono">{{ ev.time.slice(11) }}</span>
              <span
                class="event-cat"
                :style="{ color: EVENT_CATEGORIES[ev.category]?.color || 'var(--text-3)' }"
              >
                {{ EVENT_CATEGORIES[ev.category]?.label || ev.category }}
              </span>
              <span class="event-msg" :title="ev.message">{{ ev.message }}</span>
            </div>
          </div>
        </div>
      </section>
    </template>

    <div v-else-if="loading" class="empty glass-card">
      <span class="spinner"></span>
      <p>正在加载设备信息…</p>
    </div>
  </AppShell>
</template>

<style scoped>
.page-header h1 {
  font-size: 1.65rem;
  font-weight: 800;
  margin-bottom: 4px;
}

.page-header p {
  color: var(--text-3);
  font-size: 0.86rem;
  margin-bottom: 20px;
}

.refresh-hint {
  color: var(--text-3);
}

.section {
  margin-bottom: 28px;
}

.section-title {
  font-size: 1.02rem;
  font-weight: 700;
  color: var(--text-1);
  margin-bottom: 12px;
  padding-left: 10px;
  border-left: 3px solid;
  border-image: var(--accent-gradient) 1;
}

/* ============ 主机资源 ============ */
.host-grid {
  display: grid;
  grid-template-columns: 2fr 1fr;
  gap: 14px;
}

.host-card {
  padding: 18px 20px;
}

.host-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  margin-bottom: 14px;
}

.host-name {
  font-size: 1.05rem;
  font-weight: 700;
  color: var(--text-1);
}

.uptime {
  font-size: 0.78rem;
  color: var(--text-3);
}

.metric-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.metric-row {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
}

.metric-label {
  font-size: 0.86rem;
  color: var(--text-2);
}

.metric-value {
  font-size: 0.92rem;
  font-weight: 700;
}

.metric-sub {
  margin-top: 4px;
  font-size: 0.74rem;
  color: var(--text-3);
}

.bar {
  margin-top: 6px;
  height: 6px;
  border-radius: 4px;
  background: rgba(var(--overlay-rgb), 0.07);
  overflow: hidden;
}
.bar.big {
  height: 10px;
}

.bar-fill {
  height: 100%;
  border-radius: 4px;
  transition: width 0.6s ease;
  box-shadow: 0 0 8px rgba(99, 102, 241, 0.4);
}

/* 本项目占用段（叠加在硬件条上方的高亮描边） */
.project-marker {
  position: absolute;
  top: -2px;
  height: 3px;
  border-radius: 3px;
  background: var(--accent-gradient);
  box-shadow: 0 0 8px rgba(168, 85, 247, 0.8);
  transition: width 0.6s ease;
}
.bar {
  position: relative;
}

/* 队列小卡 */
.queue-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 18px 20px;
  justify-content: space-around;
}

.q-stat {
  display: flex;
  align-items: baseline;
  gap: 10px;
}

.q-value {
  font-size: 1.5rem;
  font-weight: 800;
  font-variant-numeric: tabular-nums;
  min-width: 42px;
}
.q-value.run { color: var(--warn); }
.q-value.wait { color: var(--info); }
.q-value.ok { color: var(--ok); }
.q-value.err { color: var(--err); }

.q-label {
  font-size: 0.8rem;
  color: var(--text-3);
}

/* "可清模型缓存"状态徽章：一句话说人话，替代原来孤零零的"可/否" */
.q-badge {
  display: inline-block;
  padding: 3px 12px;
  border-radius: 12px;
  font-size: 0.85rem;
  font-weight: 700;
  white-space: nowrap;
  cursor: help;
}
.q-badge.ok {
  background: rgba(52, 211, 153, 0.12);
  color: var(--ok);
  border: 1px solid rgba(52, 211, 153, 0.3);
}
.q-badge.err {
  background: rgba(251, 191, 36, 0.1);
  color: var(--warn);
  border: 1px solid rgba(251, 191, 36, 0.3);
}

/* ============ GPU 卡 ============ */
.gpu-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 14px;
}

.gpu-card {
  padding: 16px 18px;
  transition: transform 0.25s ease, box-shadow 0.25s ease;
}
.gpu-card:hover {
  transform: translateY(-2px);
  box-shadow: var(--shadow-card), 0 0 20px rgba(99, 102, 241, 0.15);
}

.gpu-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  margin-bottom: 10px;
}

.gpu-id {
  font-size: 1.05rem;
  font-weight: 800;
  color: var(--neon-1);
}

.gpu-name {
  font-size: 0.78rem;
  color: var(--text-3);
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.gpu-pct {
  font-size: 0.95rem;
  font-weight: 700;
}

.gpu-nums {
  margin-top: 8px;
  font-size: 0.8rem;
  color: var(--text-2);
}
.gpu-nums b {
  color: var(--text-1);
}

.gpu-project {
  margin-top: 3px;
  font-size: 0.78rem;
  color: var(--neon-3);
}

.gpu-svc-list {
  list-style: none;
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border-dim);
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.gpu-svc {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 0.78rem;
}

.svc-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: rgba(var(--overlay-rgb), 0.15);
  flex-shrink: 0;
}
.svc-dot.on {
  background: var(--ok);
  box-shadow: 0 0 8px var(--ok);
  animation: pulseGlow 2s ease-in-out infinite;
}

.svc-name {
  color: var(--text-2);
  flex: 1;
}

.svc-vram {
  font-size: 0.74rem;
  color: var(--neon-3);
}

.gpu-svc-none {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border-dim);
  font-size: 0.75rem;
  color: var(--text-3);
}

/* ============ 服务表 ============ */
.table-wrap {
  overflow-x: auto;
  padding: 6px;
}

.svc-table {
  width: 100%;
  border-collapse: collapse;
}

th,
td {
  padding: 11px 14px;
  text-align: left;
  font-size: 0.85rem;
  border-bottom: 1px solid var(--border-dim);
}

th {
  color: var(--text-3);
  font-weight: 600;
  font-size: 0.76rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  white-space: nowrap;
}

tbody tr:last-child td {
  border-bottom: none;
}

tbody tr {
  transition: background 0.18s ease;
}
tbody tr:hover {
  background: rgba(99, 102, 241, 0.07);
}
tbody tr.dead {
  opacity: 0.45;
}

.svc-id {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 600;
  color: var(--text-1);
  white-space: nowrap;
}

.mono {
  font-family: 'JetBrains Mono', 'Fira Code', Consolas, monospace;
}

.dim {
  color: var(--text-3);
}

.hi {
  color: var(--neon-3);
}

.gpu-chip {
  display: inline-block;
  padding: 2px 9px;
  border-radius: 10px;
  font-size: 0.76rem;
  background: rgba(34, 211, 238, 0.1);
  color: var(--neon-3);
}

.tag {
  display: inline-block;
  padding: 2px 10px;
  border-radius: 10px;
  font-size: 0.74rem;
  white-space: nowrap;
}
.tag.loaded {
  background: rgba(52, 211, 153, 0.12);
  color: var(--ok);
}
.tag.idle {
  background: rgba(var(--overlay-rgb), 0.06);
  color: var(--text-3);
}
.tag.dead-tag {
  background: rgba(248, 113, 113, 0.12);
  color: var(--err);
}
/* 自动卸载倒计时临近（<2 分钟）时的提醒色 */
.unload-soon {
  color: var(--warn);
}

/* 手动卸载按钮 */
.btn-unload {
  padding: 2px 10px;
  font-size: 12px;
  border: 1px solid rgba(248, 113, 113, 0.35);
  border-radius: 6px;
  background: rgba(248, 113, 113, 0.08);
  color: var(--err);
  cursor: pointer;
  transition: background 0.15s;
  white-space: nowrap;
}
.btn-unload:hover:not(:disabled) {
  background: rgba(248, 113, 113, 0.2);
}
.btn-unload:disabled {
  opacity: 0.45;
  cursor: wait;
}

.stale {
  color: var(--err);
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

@media (max-width: 900px) {
  .host-grid {
    grid-template-columns: 1fr;
  }
}

/* ============ 近期事件 ============ */
.events-card {
  padding: 14px 16px;
  transition: border-color 0.3s;
}
/* 有崩溃/任务失败时红框警示 */
.events-card.alert {
  border-color: rgba(248, 113, 113, 0.55);
  box-shadow: 0 0 0 1px rgba(248, 113, 113, 0.2), 0 4px 24px rgba(248, 113, 113, 0.08);
}
.events-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.events-filters {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.chip {
  font-size: 0.74rem;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: transparent;
  color: var(--text-3);
  cursor: pointer;
  transition: all 0.15s;
}
.chip:hover {
  color: var(--text-1);
  border-color: var(--text-3);
}
.chip.active {
  color: #fff;
  border-color: transparent;
  background: var(--accent-gradient);
}
.events-meta {
  font-size: 0.72rem;
  white-space: nowrap;
}
.events-scroll {
  max-height: 320px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 2px;
  transition: opacity 0.2s;
}
.events-scroll.refreshing {
  opacity: 0.55;
}
.event-row {
  display: grid;
  grid-template-columns: 62px 78px 1fr;
  gap: 10px;
  align-items: baseline;
  padding: 4px 6px;
  border-radius: 6px;
  font-size: 0.8rem;
}
.event-row:hover {
  background: rgba(255, 255, 255, 0.04);
}
.event-time {
  color: var(--text-3);
  font-size: 0.74rem;
}
.event-cat {
  font-size: 0.72rem;
  font-weight: 700;
  white-space: nowrap;
}
.event-msg {
  color: var(--text-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.events-empty {
  padding: 24px;
  text-align: center;
  color: var(--text-3);
  font-size: 0.86rem;
}
</style>
