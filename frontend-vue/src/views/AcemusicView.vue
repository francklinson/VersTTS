<script setup lang="ts">
/**
 * ACE-Music 歌曲生成：结构化 caption + 带配器注释的歌词 → /tasks/submit。
 *
 * caption 写法对质量影响极大（实测对比验证）：
 *   - 一句话 caption 会漂移成电音；
 *   - 须分行逐项描述：曲风+人声 / 速度+情绪 / 前奏乐器 / 主歌进乐器 /
 *     副歌配器 / 鼓组限制；
 *   - 歌词段落标记须带配器注释（[Chorus - Full Band, Soaring Vocals]）。
 * 本视图用结构化表单自动拼装正确格式，同时保留"高级模式"直接编辑原文。
 */
import { ref, computed } from 'vue'
import AppShell from '@/components/AppShell.vue'
import TaskStack from '@/components/TaskStack.vue'
import { useTaskStack } from '@/composables/useTaskStack'
import { useToastStore } from '@/stores/toast'

const toast = useToastStore()

// ---- 结构化 caption 六要素 ----
const genre = ref('') // 曲风+人声，如 "Emotional Mandarin folk ballad, female solo vocal"
const tempoMood = ref('') // 速度+情绪，如 "slow tempo, intimate and warm"
const introInst = ref('') // 前奏乐器
const verseInst = ref('') // 主歌进乐器
const chorusInst = ref('') // 副歌配器
const drums = ref('') // 鼓组限制，如 "minimal percussion, brushed snare only in the bridge"

const lyrics = ref('')
const duration = ref(75)
const seed = ref('')
const abc = ref(true)
const advanced = ref(false)

const CAPTION_PLACEHOLDERS = {
  genre: '如：Emotional Mandarin folk ballad, female solo vocal',
  tempoMood: '如：slow tempo, intimate and warm',
  introInst: '如：solo fingerstyle acoustic guitar in the intro',
  verseInst: '如：soft piano entering in the verse',
  chorusInst: '如：gentle strings pad in the chorus',
  drums: '如：minimal percussion, brushed snare only in the bridge',
}

const captionBuilt = computed(() => {
  const parts = [genre, tempoMood, introInst, verseInst, chorusInst, drums]
    .map((f) => f.value.trim())
    .filter(Boolean)
  return parts.join(',\n')
})

const captionFinal = computed(() => (advanced.value ? genre.value : captionBuilt.value))

const EXAMPLE = {
  genre: 'Emotional Mandarin folk ballad, female solo vocal',
  tempoMood: 'slow tempo, intimate and warm',
  introInst: 'solo fingerstyle acoustic guitar in the intro',
  verseInst: 'soft piano entering in the verse',
  chorusInst: 'gentle strings pad in the chorus',
  drums: 'minimal percussion, brushed snare only in the bridge',
  lyrics: `[Intro - Solo Acoustic Guitar]

[Verse 1 - Female Lead, Soft Piano]
窗外的雨停了
街灯把影子拉长
你留下的那把伞
还靠在门旁边

[Pre-Chorus - Strings Entering]
想说的话没说完
风把它们吹散

[Chorus - Full Warmth, Gentle Strings, Soaring Female Vocals]
如果时光能倒转
我想再走一遍那条街
哪怕结局不改变
至少好好说再见

[Outro - Solo Piano Fading]`,
}

function fillExample() {
  genre.value = EXAMPLE.genre
  tempoMood.value = EXAMPLE.tempoMood
  introInst.value = EXAMPLE.introInst
  verseInst.value = EXAMPLE.verseInst
  chorusInst.value = EXAMPLE.chorusInst
  drums.value = EXAMPLE.drums
  lyrics.value = EXAMPLE.lyrics
  advanced.value = false
}

const SECTION_TEMPLATES = [
  { label: 'Intro', text: '[Intro - ]\n\n' },
  { label: 'Verse', text: '[Verse - ]\n歌词…\n\n' },
  { label: 'Pre-Chorus', text: '[Pre-Chorus - ]\n歌词…\n\n' },
  { label: 'Chorus', text: '[Chorus - ]\n副歌歌词…\n\n' },
  { label: 'Bridge', text: '[Bridge - ]\n歌词…\n\n' },
  { label: 'Outro', text: '[Outro - ]' },
]

function insertSection(text: string) {
  lyrics.value = (lyrics.value ? lyrics.value.replace(/\s*$/, '') + '\n\n' : '') + text.trim()
}

const { tasks, submitting, submitTask, dismiss } = useTaskStack()

async function submit() {
  if (!captionFinal.value.trim()) {
    toast.show(advanced.value ? '请填写风格描述' : '请至少填写曲风+人声一行', true)
    return
  }
  if (!lyrics.value.trim()) {
    toast.show('请填写歌词', true)
    return
  }

  const fd = new FormData()
  fd.append('model', 'acemusic')
  fd.append('mode', abc.value ? 'on' : 'off')
  fd.append('text', lyrics.value)
  fd.append('caption', captionFinal.value)
  fd.append('duration', String(duration.value))
  if (seed.value.trim()) fd.append('seed', seed.value)

  await submitTask(fd, {
    doneToast: '歌曲生成完成！',
    processingText: '🎵 正在生成歌曲（先谱曲后演唱，通常需要 1-10 分钟）...',
  })
}
</script>

<template>
  <AppShell>
    <div class="acemusic-page">
      <header class="page-header">
        <h1>🎼 ACE-Music 歌曲生成</h1>
        <p>
          WildSongBench 开源榜第一（6.582）。结构化风格 + 带配器注释的歌词 → 48kHz
          立体声完整歌曲。写法直接影响质量，请参考模板填写。
        </p>
      </header>

      <section class="form-card">
        <!-- 风格描述：结构化 or 高级直编 -->
        <div class="field">
          <div class="field-head">
            <label>风格描述（caption）</label>
            <div class="field-actions">
              <button class="mini-btn" type="button" @click="fillExample">填入示例</button>
              <label class="toggle">
                <input v-model="advanced" type="checkbox" />
                高级模式（直接编辑原文）
              </label>
            </div>
          </div>

          <template v-if="!advanced">
            <div class="caption-grid">
              <div class="caption-row">
                <span class="caption-label">曲风+人声 *</span>
                <input v-model="genre" type="text" :placeholder="CAPTION_PLACEHOLDERS.genre" />
              </div>
              <div class="caption-row">
                <span class="caption-label">速度+情绪</span>
                <input v-model="tempoMood" type="text" :placeholder="CAPTION_PLACEHOLDERS.tempoMood" />
              </div>
              <div class="caption-row">
                <span class="caption-label">前奏乐器</span>
                <input v-model="introInst" type="text" :placeholder="CAPTION_PLACEHOLDERS.introInst" />
              </div>
              <div class="caption-row">
                <span class="caption-label">主歌进乐器</span>
                <input v-model="verseInst" type="text" :placeholder="CAPTION_PLACEHOLDERS.verseInst" />
              </div>
              <div class="caption-row">
                <span class="caption-label">副歌配器</span>
                <input v-model="chorusInst" type="text" :placeholder="CAPTION_PLACEHOLDERS.chorusInst" />
              </div>
              <div class="caption-row">
                <span class="caption-label">鼓组限制</span>
                <input v-model="drums" type="text" :placeholder="CAPTION_PLACEHOLDERS.drums" />
              </div>
            </div>
            <p class="help">
              拼装结果（英文 caption 效果最稳，中文歌词没问题）：<code>{{ captionBuilt || '（待填写）' }}</code>
            </p>
          </template>
          <template v-else>
            <textarea v-model="genre" rows="6" placeholder="分行逐项描述，每行一个维度：曲风+人声 / 速度+情绪 / 前奏乐器 / 主歌进乐器 / 副歌配器 / 鼓组"></textarea>
          </template>
        </div>

        <!-- 歌词 -->
        <div class="field">
          <div class="field-head">
            <label>歌词</label>
            <div class="field-actions">
              <button
                v-for="t in SECTION_TEMPLATES"
                :key="t.label"
                class="mini-btn"
                type="button"
                @click="insertSection(t.text)"
              >
                +{{ t.label }}
              </button>
            </div>
          </div>
          <textarea v-model="lyrics" rows="12" placeholder="[Intro - Solo Acoustic Guitar]&#10;&#10;[Verse - Female Lead, Soft Piano]&#10;歌词..."></textarea>
          <p class="help">
            段落标记须带配器注释，如 <code>[Chorus - Full Band, Soaring Vocals]</code>——注释会直接传导到生成条件
          </p>
        </div>

        <!-- 参数 -->
        <div class="param-row">
          <div class="param">
            <label for="durationInput">时长（秒）：{{ duration }}</label>
            <input id="durationInput" v-model.number="duration" type="range" min="30" max="300" step="5" />
            <p class="help">建议 60–120s（结构完整）；生成耗时约为时长的 2-4 倍</p>
          </div>
          <div class="param">
            <label for="seedInput">Seed</label>
            <input id="seedInput" v-model="seed" type="text" placeholder="留空随机" />
          </div>
          <div class="param">
            <label class="toggle">
              <input v-model="abc" type="checkbox" />
              先写乐谱再生成（推荐，质量更稳）
            </label>
          </div>
        </div>

        <button class="btn-generate" :disabled="submitting" @click="submit">
          {{ submitting ? '提交中...' : '🎼 生成歌曲' }}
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

.field-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}

.field-head label {
  margin-bottom: 0;
}

.field-actions {
  display: flex;
  gap: 6px;
  align-items: center;
  flex-wrap: wrap;
}

.mini-btn {
  padding: 3px 10px;
  font-size: 0.78rem;
  border: 1px solid var(--border-mid);
  border-radius: 6px;
  background: var(--bg-3);
  color: var(--text-2);
  cursor: pointer;
}

.mini-btn:hover {
  border-color: var(--neon-1);
  color: var(--text-1);
}

.toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 0.82rem;
  font-weight: 400;
  color: var(--text-2);
  cursor: pointer;
}

.caption-grid {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.caption-row {
  display: grid;
  grid-template-columns: 110px 1fr;
  gap: 10px;
  align-items: center;
}

.caption-label {
  font-size: 0.82rem;
  color: var(--text-2);
  text-align: right;
}

textarea,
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
input:focus {
  outline: none;
  border-color: var(--neon-1);
  background: var(--bg-2);
}

input[type='range'] {
  width: 100%;
}

.help {
  margin-top: 4px;
  font-size: 0.8rem;
  color: var(--text-3);
}

.help code {
  white-space: pre-wrap;
  word-break: break-all;
  color: var(--text-2);
}

.param-row {
  display: grid;
  grid-template-columns: 2fr 1fr 1fr;
  gap: 14px;
  align-items: start;
}

.btn-generate {
  padding: 13px;
  border: none;
  border-radius: 10px;
  background: linear-gradient(135deg, #f6d365 0%, #fda085 100%);
  color: #3a2a10;
  font-size: 1rem;
  font-weight: 700;
  cursor: pointer;
  transition: all 0.2s;
}

.btn-generate:hover:not(:disabled) {
  transform: translateY(-1px);
  box-shadow: 0 6px 18px rgba(246, 211, 101, 0.4);
}

.btn-generate:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

@media (max-width: 760px) {
  .param-row {
    grid-template-columns: 1fr;
  }

  .caption-row {
    grid-template-columns: 1fr;
  }

  .caption-label {
    text-align: left;
  }
}
</style>
