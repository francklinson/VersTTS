<script setup lang="ts">
/**
 * Dasheng 音效生成：中文描述 → 结构化 prompt → /tasks/submit。
 * 对齐旧页 PRESETS + buildPrompt 逻辑（预设用打磨好的英文标签，自定义按关键词选维度）。
 */
import { ref } from 'vue'
import AppShell from '@/components/AppShell.vue'
import TaskStack from '@/components/TaskStack.vue'
import { useTaskStack } from '@/composables/useTaskStack'
import { useToastStore } from '@/stores/toast'

const PRESETS: Record<string, { zh: string; en: string; dim: string; enSfx?: string; enMusic?: string; enEnv?: string }> = {
  ding: {
    zh: '清脆柔和的两声叮咚提示音，响两声之后保持安静，干净无杂音',
    en: 'A single notification alert: two clean soft chimes ring once at the very beginning, followed by complete silence and quiet room tone. No repeated ringing.',
    dim: 'sfx', enSfx: 'Exactly two gentle bell tones at the start, then still quietness.',
  },
  door: {
    zh: '有力的三下敲门声，敲完之后是安静的房间',
    en: 'Three firm knocks on a wooden door with even rhythm, followed by quiet stillness in an empty room.',
    dim: 'sfx', enSfx: 'Three firm knocks at the start, then silence.',
  },
  bell: {
    zh: '清亮的家用门铃声，叮咚两声之后安静',
    en: 'A bright residential doorbell ringing ding-dong once, followed by quiet hallway ambience.',
    dim: 'sfx', enSfx: 'A single ding-dong doorbell ring, then silence.',
  },
  bird: {
    zh: '清晨的鸟鸣声，几只小鸟在树枝上欢快鸣叫',
    en: 'Birds chirping cheerfully on tree branches in the early morning.',
    dim: 'env', enEnv: 'Fresh early morning outdoor ambience with gentle breeze.',
  },
  rain: {
    zh: '柔和的雨声打在窗户上，安静的夜晚',
    en: 'Gentle rain falling continuously on a window during a quiet night.',
    dim: 'env', enEnv: 'Quiet night room tone, soft wind outside.',
  },
  button: {
    zh: '清脆的按键点击音，UI 界面操作反馈，点击之后安静',
    en: 'A single crisp UI click sound for interface feedback, followed by quiet room tone. No repeated clicks.',
    dim: 'sfx', enSfx: 'One clean button tap at the start, then silence.',
  },
  alarm: {
    zh: '急促的闹钟铃声，循环响铃',
    en: 'An urgent alarm clock ringing continuously in repeating bursts for the whole clip.',
    dim: 'sfx', enSfx: 'Repeating alarm bursts, constant and urgent.',
  },
  bgm: {
    zh: '轻柔舒缓的钢琴背景轻音乐',
    en: 'Soft gentle piano background music, light and relaxing, playing continuously.',
    dim: 'music', enMusic: 'Slow, soft piano melody, warm and soothing.',
  },
}

/** 中文描述 → 结构化 prompt（预设用英文标签，自定义按关键词选维度标签） */
function buildPrompt(zhText: string): string {
  const t = zhText.trim()
  for (const k in PRESETS) {
    if (PRESETS[k].zh === t) {
      const p = PRESETS[k]
      let prompt = `<|caption|> ${p.en}`
      if (p.enSfx) prompt += ` <|sfx|> ${p.enSfx}`
      if (p.enMusic) prompt += ` <|music|> ${p.enMusic}`
      if (p.enEnv) prompt += ` <|env|> ${p.enEnv}`
      return prompt
    }
  }
  let prompt = `<|caption|> ${t}`
  if (/音乐|轻音乐|钢琴|吉他|旋律|bgm/i.test(t)) {
    prompt += ` <|music|> ${t}`
  } else if (/雨|风|环境|氛围|鸟|街道|咖啡|森林|海边|夜晚/i.test(t)) {
    prompt += ` <|env|> ${t}`
  } else {
    prompt += ` <|sfx|> ${t}`
  }
  return prompt
}

const toast = useToastStore()

const caption = ref('')
const numSteps = ref('45')
const seed = ref('')

const { tasks, submitting, submitTask, dismiss } = useTaskStack()

function applyPreset(key: string) {
  caption.value = PRESETS[key].zh
}

async function submit() {
  if (!caption.value.trim()) {
    toast.show('请描述你想要的声音', true)
    return
  }

  const fd = new FormData()
  fd.append('model', 'dasheng')
  fd.append('mode', 'default')
  fd.append('text', buildPrompt(caption.value))
  fd.append('num_steps', numSteps.value)
  if (seed.value.trim()) fd.append('seed', seed.value)

  await submitTask(fd, {
    doneToast: '音效生成完成！',
    processingText: '🔧 正在生成音效，请稍候...',
  })
}
</script>

<template>
  <AppShell>
    <div class="dasheng-page">
      <header class="page-header">
        <h1>🔔 Dasheng 音效生成</h1>
        <p>用文字描述生成音效、环境声或背景音乐</p>
      </header>

      <section class="form-card">
        <div class="field">
          <label>快速预设</label>
          <div class="preset-grid">
            <button
              v-for="(p, key) in PRESETS"
              :key="key"
              class="preset-chip"
              :class="{ active: caption === p.zh }"
              @click="applyPreset(key as string)"
            >
              {{ p.zh.slice(0, 12) }}
            </button>
          </div>
        </div>

        <div class="field">
          <label for="captionInput">声音描述</label>
          <textarea
            id="captionInput"
            v-model="caption"
            rows="3"
            placeholder="如：柔和的雨声打在窗户上，安静的夜晚"
          ></textarea>
          <p class="help">点击预设可直接填入；自定义描述会按关键词自动归类（音乐/环境/音效）</p>
        </div>

        <div class="param-row">
          <div class="param">
            <label for="stepsSelect">生成步数</label>
            <select id="stepsSelect" v-model="numSteps">
              <option value="25">25（快速）</option>
              <option value="45">45（推荐）</option>
              <option value="60">60（精细）</option>
            </select>
          </div>
          <div class="param">
            <label for="seedInput">Seed</label>
            <input id="seedInput" v-model="seed" type="text" placeholder="留空随机" />
          </div>
        </div>

        <button class="btn-generate" :disabled="submitting" @click="submit">
          {{ submitting ? '提交中...' : '🔔 生成音效' }}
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

.preset-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.preset-chip {
  padding: 6px 12px;
  border: 1px solid var(--border-mid);
  border-radius: 16px;
  background: var(--bg-2);
  color: var(--text-2);
  font-size: 0.82rem;
  cursor: pointer;
  transition: all 0.2s;
}

.preset-chip.active {
  background: rgba(251, 191, 36, 0.1);
  border-color: #ffcc80;
  color: var(--warn);
  font-weight: 600;
}

textarea,
select,
input {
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
  border-color: #f6a23c;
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
  background: linear-gradient(135deg, #f59e0b 0%, #f97316 100%);
  color: #fff;
  font-size: 1rem;
  font-weight: 700;
  cursor: pointer;
  transition: all 0.2s;
}

.btn-generate:hover:not(:disabled) {
  transform: translateY(-1px);
  box-shadow: 0 6px 18px rgba(246, 162, 60, 0.4);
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
