<script setup lang="ts">
/**
 * 统一音频播放器：替代原生 <audio controls>（原生控件无法跟随深色主题且各浏览器样式不一）。
 * 功能：播放/暂停、进度条（可点可拖）、当前/总时长、音量、倍速、下载。
 * 纯组件实现，无第三方依赖；src 变化自动重置。
 */
import { ref, computed, watch, onBeforeUnmount } from 'vue'

const props = defineProps<{
  src: string
  /** 下载文件名（缺省从 URL 提取） */
  filename?: string
  /** 紧凑模式（列表内嵌多播放器时用，隐藏音量/倍速） */
  compact?: boolean
}>()

/** 开始播放时通知父组件（用于多播放器互斥） */
const emit = defineEmits<{ play: [instance: { pause: () => void }] }>()

const audioEl = ref<HTMLAudioElement | null>(null)
const playing = ref(false)
const currentTime = ref(0)
const duration = ref(0)
const volume = ref(1)
const muted = ref(false)
const rate = ref(1)
/** 拖动进度中不回写 audio.currentTime，松手才生效 */
const seeking = ref(false)
const seekHover = ref<number | null>(null)

const progress = computed(() => (duration.value ? (currentTime.value / duration.value) * 100 : 0))

function fmtTime(sec: number): string {
  if (!isFinite(sec) || sec < 0) return '0:00'
  const m = Math.floor(sec / 60)
  const s = Math.floor(sec % 60)
  return `${m}:${String(s).padStart(2, '0')}`
}

const totalTime = computed(() => fmtTime(duration.value))
const curTime = computed(() => fmtTime(currentTime.value))

/* ===== 播放控制 ===== */
/** 供父组件互斥暂停用的稳定实例引用（@play 事件载荷） */
const exposed = { pause: () => audioEl.value?.pause() }
defineExpose(exposed)

function toggle() {
  const a = audioEl.value
  if (!a) return
  if (a.paused) a.play().catch(() => {})
  else a.pause()
}

function seekTo(clientX: number, el: HTMLElement) {
  const rect = el.getBoundingClientRect()
  const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width))
  if (audioEl.value && duration.value) audioEl.value.currentTime = ratio * duration.value
}

function onProgressClick(e: MouseEvent) {
  seeking.value = true
  seekTo(e.clientX, e.currentTarget as HTMLElement)
  seeking.value = false
}

function onProgressMove(e: MouseEvent) {
  const el = e.currentTarget as HTMLElement
  const rect = el.getBoundingClientRect()
  seekHover.value = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width))
}

function onProgressLeave() {
  seekHover.value = null
}

/* 音频元素事件回写 */
function onTimeUpdate() {
  if (!seeking.value && audioEl.value) currentTime.value = audioEl.value.currentTime
}
function onLoadedMeta() {
  if (audioEl.value) duration.value = audioEl.value.duration || 0
}
function onEnded() {
  playing.value = false
  if (audioEl.value) currentTime.value = 0
}

watch(
  () => props.src,
  () => {
    playing.value = false
    currentTime.value = 0
    duration.value = 0
  },
)

/* 页面卸载时停止播放（组件销毁 audio 元素随 DOM 移除，但显式 pause 更稳） */
onBeforeUnmount(() => audioEl.value?.pause())

const RATES = [1, 1.25, 1.5, 2]
function cycleRate() {
  const idx = RATES.indexOf(rate.value)
  const next = RATES[(idx + 1) % RATES.length]
  rate.value = next
  if (audioEl.value) audioEl.value.playbackRate = next
}

function toggleMute() {
  muted.value = !muted.value
  if (audioEl.value) audioEl.value.muted = muted.value
}

function setVolume(e: Event) {
  const v = Number((e.target as HTMLInputElement).value)
  volume.value = v
  muted.value = v === 0
  if (audioEl.value) {
    audioEl.value.volume = v
    audioEl.value.muted = muted.value
  }
}

const downloadName = computed(() => props.filename || props.src.split('/').pop() || 'audio.wav')
</script>

<template>
  <div class="player" :class="{ compact }">
    <audio
      ref="audioEl"
      :src="src"
      preload="metadata"
      @play="playing = true; emit('play', exposed)"
      @pause="playing = false"
      @timeupdate="onTimeUpdate"
      @loadedmetadata="onLoadedMeta"
      @ended="onEnded"
    ></audio>

    <!-- 播放/暂停 -->
    <button class="btn-play" type="button" @click="toggle" :title="playing ? '暂停' : '播放'">
      <svg v-if="!playing" viewBox="0 0 24 24" class="icon">
        <path d="M8 5v14l11-7z" fill="currentColor" />
      </svg>
      <svg v-else viewBox="0 0 24 24" class="icon">
        <path d="M6 5h4v14H6zM14 5h4v14h-4z" fill="currentColor" />
      </svg>
    </button>

    <div class="main">
      <!-- 时间 + 进度条 -->
      <div class="timeline">
        <span class="time mono">{{ curTime }}</span>
        <div
          class="progress"
          @click="onProgressClick"
          @mousemove="onProgressMove"
          @mouseleave="onProgressLeave"
        >
          <div class="progress-track">
            <div class="progress-fill" :style="{ width: progress + '%' }"></div>
            <div
              v-if="seekHover !== null"
              class="progress-hover"
              :style="{ width: seekHover * 100 + '%' }"
            ></div>
            <div class="progress-thumb" :style="{ left: progress + '%' }"></div>
          </div>
        </div>
        <span class="time mono">{{ totalTime }}</span>
      </div>

      <!-- 音量 / 倍速 / 下载（紧凑模式隐藏） -->
      <div v-if="!compact" class="extras">
        <div class="volume">
          <button class="btn-mini" type="button" @click="toggleMute" :title="muted ? '取消静音' : '静音'">
            <svg v-if="!muted && volume > 0" viewBox="0 0 24 24" class="icon-sm">
              <path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3a4.5 4.5 0 0 0-2.5-4v8a4.5 4.5 0 0 0 2.5-4zM14 3.2v2.1a7 7 0 0 1 0 13.4v2.1a9 9 0 0 0 0-17.6z" fill="currentColor" />
            </svg>
            <svg v-else viewBox="0 0 24 24" class="icon-sm">
              <path d="M3 9v6h4l5 5V4L7 9H3zm13.6 3 2.7-2.7-1.4-1.4-2.7 2.7-2.7-2.7-1.4 1.4 2.7 2.7-2.7 2.7 1.4 1.4 2.7-2.7 2.7 2.7 1.4-1.4-2.7-2.7z" fill="currentColor" />
            </svg>
          </button>
          <input
            class="volume-slider"
            type="range"
            min="0"
            max="1"
            step="0.05"
            :value="muted ? 0 : volume"
            @input="setVolume"
            title="音量"
          />
        </div>
        <button class="btn-mini btn-rate" type="button" @click="cycleRate" title="播放倍速">
          {{ rate }}×
        </button>
        <a class="btn-mini btn-dl" :href="src" :download="downloadName" title="下载音频">⬇</a>
      </div>
    </div>
  </div>
</template>

<style scoped>
.player {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 14px;
  background: var(--bg-3);
  border: 1px solid var(--border-dim);
  border-radius: 12px;
  transition: border-color 0.2s ease, box-shadow 0.2s ease;
}
.player:hover {
  border-color: rgba(99, 102, 241, 0.4);
}

/* 播放按钮：渐变圆钮 */
.btn-play {
  flex-shrink: 0;
  width: 42px;
  height: 42px;
  display: flex;
  align-items: center;
  justify-content: center;
  border: none;
  border-radius: 50%;
  background: var(--accent-gradient);
  color: #fff;
  cursor: pointer;
  box-shadow: 0 3px 12px rgba(99, 102, 241, 0.4);
  transition: transform 0.18s ease, box-shadow 0.18s ease;
}
.btn-play:hover {
  transform: scale(1.08);
  box-shadow: 0 4px 18px rgba(168, 85, 247, 0.55);
}
.btn-play:active {
  transform: scale(0.96);
}
.icon {
  width: 20px;
  height: 20px;
}
/* 三角居中微调 */
.btn-play .icon:first-child {
  margin-left: 2px;
}

.main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.timeline {
  display: flex;
  align-items: center;
  gap: 10px;
}

.time {
  font-size: 0.76rem;
  color: var(--text-3);
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
  min-width: 34px;
}
.time:last-child {
  text-align: right;
}

.mono {
  font-family: 'JetBrains Mono', 'Fira Code', Consolas, monospace;
}

/* 进度条 */
.progress {
  flex: 1;
  padding: 6px 0;
  cursor: pointer;
}
.progress-track {
  position: relative;
  height: 5px;
  border-radius: 3px;
  background: rgba(var(--overlay-rgb), 0.1);
  overflow: visible;
}
.progress-fill {
  height: 100%;
  border-radius: 3px;
  background: var(--accent-gradient);
  box-shadow: 0 0 8px rgba(99, 102, 241, 0.5);
  transition: width 0.15s linear;
}
.progress-hover {
  position: absolute;
  top: 0;
  left: 0;
  height: 100%;
  border-radius: 3px;
  background: rgba(var(--overlay-rgb), 0.15);
  pointer-events: none;
}
.progress-thumb {
  position: absolute;
  top: 50%;
  width: 11px;
  height: 11px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 0 8px rgba(99, 102, 241, 0.8);
  transform: translate(-50%, -50%) scale(0);
  transition: transform 0.15s ease;
}
.progress:hover .progress-thumb {
  transform: translate(-50%, -50%) scale(1);
}

/* 底排小控件 */
.extras {
  display: flex;
  align-items: center;
  gap: 12px;
}

.volume {
  display: flex;
  align-items: center;
  gap: 6px;
}

.volume-slider {
  width: 72px;
  height: 4px;
  accent-color: var(--neon-1);
  cursor: pointer;
}

.btn-mini {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 28px;
  height: 28px;
  padding: 0 6px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  background: rgba(var(--overlay-rgb), 0.04);
  color: var(--text-2);
  font-size: 0.78rem;
  cursor: pointer;
  text-decoration: none;
  transition: all 0.18s ease;
}
.btn-mini:hover {
  border-color: rgba(99, 102, 241, 0.55);
  color: var(--text-1);
  background: rgba(99, 102, 241, 0.1);
}

.icon-sm {
  width: 15px;
  height: 15px;
}

.btn-rate {
  font-variant-numeric: tabular-nums;
  font-weight: 600;
  font-family: 'JetBrains Mono', 'Fira Code', Consolas, monospace;
}

.btn-dl {
  font-size: 0.85rem;
}

/* 紧凑模式：更小、单行 */
.player.compact {
  padding: 7px 10px;
  gap: 10px;
}
.player.compact .btn-play {
  width: 32px;
  height: 32px;
}
.player.compact .icon {
  width: 15px;
  height: 15px;
}
.player.compact .time {
  min-width: 30px;
  font-size: 0.72rem;
}
.player.compact .progress-track {
  height: 4px;
}
.player.compact .progress-thumb {
  width: 9px;
  height: 9px;
}
</style>
