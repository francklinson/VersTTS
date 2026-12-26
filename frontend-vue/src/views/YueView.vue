<script setup lang="ts">
/**
 * YuE 歌曲生成：风格 + 歌词 + CoT 模式 → /tasks/submit。
 * 对齐旧页 collectParams：lyrics 走 text 字段。
 * 支持并行提交：上一个任务未完成也能继续提交（useTaskStack）。
 */
import { ref } from 'vue'
import AppShell from '@/components/AppShell.vue'
import TaskStack from '@/components/TaskStack.vue'
import { useTaskStack } from '@/composables/useTaskStack'
import { useToastStore } from '@/stores/toast'

const toast = useToastStore()

const style = ref('')
const lyrics = ref('')
const cot = ref('full')
const seed = ref('')

const { tasks, submitting, submitTask, dismiss } = useTaskStack()

async function submit() {
  if (!style.value.trim()) {
    toast.show('请填写风格描述', true)
    return
  }
  if (!lyrics.value.trim()) {
    toast.show('请填写歌词', true)
    return
  }

  const fd = new FormData()
  fd.append('model', 'yue')
  fd.append('mode', cot.value) // cot: full/melody/off
  fd.append('text', lyrics.value)
  fd.append('style', style.value)
  if (seed.value.trim()) fd.append('seed', seed.value)

  await submitTask(fd, {
    doneToast: '歌曲生成完成！',
    processingText: '🔧 正在生成歌曲，通常需要数分钟...',
  })
}
</script>

<template>
  <AppShell>
    <div class="yue-page">
      <header class="page-header">
        <h1>🎵 YuE 歌曲生成</h1>
        <p>从歌词与风格描述生成完整歌曲（人声+伴奏），生成耗时约数分钟</p>
      </header>

      <section class="form-card">
        <div class="field">
          <label for="styleInput">风格描述</label>
          <textarea
            id="styleInput"
            v-model="style"
            rows="3"
            placeholder="如：流行女声，钢琴伴奏，抒情，4/4拍，B小调"
          ></textarea>
          <p class="help">描述想要的曲风、人声、配器等，越具体效果越好</p>
        </div>

        <div class="field">
          <label for="lyricsInput">歌词</label>
          <textarea
            id="lyricsInput"
            v-model="lyrics"
            rows="10"
            placeholder="[verse]&#10;第一段歌词...&#10;[chorus]&#10;副歌歌词..."
          ></textarea>
          <p class="help">用 [verse]/[chorus]/[bridge] 等标签分段，模型按段落结构谱曲</p>
        </div>

        <div class="param-row">
          <div class="param">
            <label for="cotSelect">生成模式</label>
            <select id="cotSelect" v-model="cot">
              <option value="full">完整模式（人声+伴奏，最慢）</option>
              <option value="melody">旋律模式（中等）</option>
              <option value="off">关闭 CoT（最快）</option>
            </select>
          </div>
          <div class="param">
            <label for="seedInput">Seed</label>
            <input id="seedInput" v-model="seed" type="text" placeholder="留空随机" />
          </div>
        </div>

        <button class="btn-generate" :disabled="submitting" @click="submit">
          {{ submitting ? '提交中...' : '🎵 生成歌曲' }}
        </button>
      </section>

      <TaskStack :tasks="tasks" :dismiss="dismiss" />
    </div>
  </AppShell>
</template>

<style scoped>
.page-header h1 {
  font-size: 1.5rem;
  color: var(--text-1);
  margin-bottom: 4px;
}

.page-header p {
  color: var(--text-2);
  font-size: 0.92rem;
  margin-bottom: 20px;
}

.form-card {
  display: flex;
  flex-direction: column;
  gap: 18px;
  padding: 24px;
  background: var(--bg-2);
  border-radius: 14px;
  box-shadow: var(--shadow-card);
}

.field label,
.param label {
  display: block;
  font-size: 0.9rem;
  font-weight: 600;
  color: var(--text-1);
  margin-bottom: 6px;
}

textarea,
select,
input[type='text'] {
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  font-size: 0.95rem;
  font-family: inherit;
  background: var(--bg-3);
}

textarea:focus,
select:focus,
input:focus {
  outline: none;
  border-color: var(--neon-1);
  background: var(--bg-2);
}

.help {
  margin-top: 4px;
  font-size: 0.8rem;
  color: var(--text-3);
}

.param-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px;
}

.btn-generate {
  padding: 13px;
  border: none;
  border-radius: 10px;
  background: linear-gradient(135deg, #c471f5 0%, #fa71cd 100%);
  color: white;
  font-size: 1rem;
  font-weight: 700;
  cursor: pointer;
  transition: all 0.2s;
}

.btn-generate:hover:not(:disabled) {
  transform: translateY(-1px);
  box-shadow: 0 6px 18px rgba(196, 113, 245, 0.4);
}

.btn-generate:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

@media (max-width: 640px) {
  .param-row {
    grid-template-columns: 1fr;
  }
}
</style>
