<script setup lang="ts">
/**
 * 生成结果栈：渲染 useTaskStack 的任务列表（新的在前），每条可独立关闭。
 * 支持批量结果的勾选与 ZIP 下载；父组件通过 slot 自定义每条结果的批量操作区。
 */
import AudioPlayer from '@/components/AudioPlayer.vue'
import type { StackTask } from '@/composables/useTaskStack'

const props = defineProps<{
  tasks: StackTask[]
  dismiss: (t: StackTask) => void
  batchDownload?: (selected: string[], t: StackTask) => void
}>()

function toggle(t: StackTask, filename: string) {
  if (t.batchSelected.has(filename)) t.batchSelected.delete(filename)
  else t.batchSelected.add(filename)
}

function toggleAll(t: StackTask) {
  if (t.batchSelected.size === t.batchItems.length) t.batchSelected.clear()
  else t.batchSelected = new Set(t.batchItems.map((b) => b.filename))
}

function downloadSelected(t: StackTask) {
  if (!t.batchSelected.size) return
  props.batchDownload?.(Array.from(t.batchSelected), t)
}
</script>

<template>
  <section v-for="(t, i) in tasks" :key="t.taskId ?? `pending-${i}`" class="result-section glass-card fade-slide-up">
    <div class="result-head">
      <h3>🎵 生成结果</h3>
      <button class="btn-ghost btn-close" title="关闭" @click="dismiss(t)">✕</button>
    </div>
    <div class="status-bar" :class="`st-${t.statusType}`">{{ t.statusText }}</div>

    <!-- 单条结果 -->
    <template v-if="t.audioUrl">
      <AudioPlayer class="audio-player" :src="t.audioUrl" />
      <a class="btn-neon btn-download" :href="t.audioUrl" :download="t.audioUrl.split('/').pop()">
        ⬇️ 下载音频
      </a>
    </template>

    <!-- 批量结果 -->
    <template v-else-if="t.batchItems.length">
      <div class="batch-toolbar">
        <button class="btn-ghost btn-sm" @click="toggleAll(t)">
          {{ t.batchSelected.size === t.batchItems.length ? '取消全选' : '全选' }}
        </button>
        <span class="sel-count">已选 {{ t.batchSelected.size }}/{{ t.batchItems.length }}</span>
        <button class="btn-ghost btn-sm" @click="downloadSelected(t)">⬇️ 下载选中 ZIP</button>
      </div>
      <div class="batch-grid">
        <div
          v-for="(b, i) in t.batchItems"
          :key="b.filename"
          class="batch-item"
          :class="{ selected: t.batchSelected.has(b.filename) }"
          @click="toggle(t, b.filename)"
        >
          <div class="batch-item-head">
            <span class="batch-num">#{{ i + 1 }}</span>
            <input
              type="checkbox"
              :checked="t.batchSelected.has(b.filename)"
              @click.stop
              @change="toggle(t, b.filename)"
            />
          </div>
          <AudioPlayer compact :src="b.url" />
        </div>
      </div>
    </template>
  </section>
</template>

<style scoped>
.result-section {
  margin-top: 22px;
  padding: 22px;
}

.result-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 12px;
}

.result-head h3 {
  font-size: 1.05rem;
}

.btn-close {
  padding: 4px 10px;
  font-size: 0.9rem;
  color: var(--text-3);
}

.btn-close:hover {
  color: var(--text-1);
}

.status-bar {
  padding: 11px 14px;
  border-radius: 10px;
  font-size: 0.92rem;
  margin-bottom: 14px;
  border: 1px solid transparent;
}
.st-queued {
  background: rgba(34, 211, 238, 0.08);
  color: var(--info);
  border-color: rgba(34, 211, 238, 0.3);
}
.st-processing {
  background: rgba(251, 191, 36, 0.08);
  color: var(--warn);
  border-color: rgba(251, 191, 36, 0.3);
}
.st-success {
  background: rgba(52, 211, 153, 0.08);
  color: var(--ok);
  border-color: rgba(52, 211, 153, 0.3);
}
.st-error {
  background: rgba(248, 113, 113, 0.08);
  color: var(--err);
  border-color: rgba(248, 113, 113, 0.3);
}

.audio-player {
  width: 100%;
  margin-bottom: 14px;
}

.btn-download {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 11px 22px;
  font-size: 0.92rem;
}

.batch-toolbar {
  display: flex;
  align-items: center;
  gap: 14px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}

.sel-count {
  font-size: 0.85rem;
  color: var(--text-2);
}

.batch-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 12px;
}

.batch-item {
  padding: 12px;
  background: var(--bg-3);
  border: 1px solid var(--border-dim);
  border-radius: 10px;
  cursor: pointer;
  transition: all 0.2s;
}

.batch-item:hover {
  border-color: rgba(99, 102, 241, 0.5);
}

.batch-item.selected {
  border-color: var(--neon-1);
  background: rgba(99, 102, 241, 0.08);
  box-shadow: var(--glow-neon);
}

.batch-item-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}

.batch-num {
  font-size: 0.8rem;
  font-weight: 700;
  color: var(--text-2);
}

.batch-item audio {
  width: 100%;
  height: 34px;
}

.btn-sm {
  padding: 6px 14px;
  font-size: 0.82rem;
}
</style>
