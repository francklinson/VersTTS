<script setup lang="ts">
/**
 * 通用引擎页：一份 EngineConfig 驱动完整页面（模式切换 + 表单 + 提交 + SSE/轮询任务跟踪）。
 * 新增引擎只需在 src/engines/index.ts 加配置。
 * 支持批量抽卡：engine.batchModes 声明的模式显示数量选择，走 /tts/batch/generate。
 * 支持并行提交：每次生成立一条独立跟踪（useTaskStack），上一个未完成也能提交下一个。
 */
import { ref, computed, reactive, watch } from 'vue'
import { useRoute } from 'vue-router'
import AppShell from '@/components/AppShell.vue'
import EngineForm from '@/components/EngineForm.vue'
import TaskStack from '@/components/TaskStack.vue'
import { getEngine, TTS_USAGE, type EngineConfig } from '@/engines'
import { apiFetch } from '@/api/client'
import { useTaskStack } from '@/composables/useTaskStack'
import { useToastStore } from '@/stores/toast'

const route = useRoute()
const toast = useToastStore()

const engine = computed<EngineConfig | undefined>(() => {
  const e = getEngine(route.params.key as string)
  return e?.hidden ? undefined : e  // hidden 引擎视为不存在（直链也不显示）
})
const activeMode = ref(engine.value?.modes[0].value ?? '')

// 使用指南：引擎专属配置优先，未配置则回退通用 TTS 流程
const usage = computed(() => engine.value?.usage ?? TTS_USAGE)
const showUsage = ref(true)
// 算法档案（设计思想/来源/特点/已知问题），未配置则不显示
const showProfile = ref(true)

// 表单值字典：模式 -> { 字段名 -> 值 }（字段名即 FormData 键）
const formValues = reactive<Record<string, Record<string, string>>>({})
for (const m of engine.value?.modes ?? []) {
  formValues[m.value] = {}
}

const currentFields = computed(
  () => engine.value?.modes.find((m) => m.value === activeMode.value)?.fields ?? []
)
const currentModeDesc = computed(
  () => engine.value?.modes.find((m) => m.value === activeMode.value)?.description
)

// 当前模式是否支持批量抽卡
const batchEnabled = ref(false)
const batchCount = ref(10)
const batchSupported = computed(
  () => engine.value?.batchModes?.includes(activeMode.value) ?? false
)
// 切到不支持批量的模式后必须复位开关：submit() 只看 batchEnabled 决定 endpoint，
// 否则用户以为在单条生成，实际提交到 /tts/batch/generate 且 count=10
watch([activeMode, batchSupported], ([, supported]) => {
  if (!supported) batchEnabled.value = false
})

/** 「填入示例」：把当前模式的每个字段填上示例值（example 或 placeholder 回退），
 *  滑块/数字用 defaultValue（无则取中间值），让新用户点一下就能看到标准输入长什么样。 */
function fillExamples() {
  const target = formValues[activeMode.value]
  for (const f of currentFields.value) {
    if (f.type === 'speakersMulti') continue
    if (f.type === 'slider' || f.type === 'number') {
      const v = f.defaultValue ?? (f.min !== undefined && f.max !== undefined ? (f.min + f.max) / 2 : '')
      target[f.name] = String(v)
    } else if (f.example !== undefined) {
      target[f.name] = f.example
    } else if (f.options?.length) {
      target[f.name] = String(f.options[0].value)
    }
    // 无 example 的文本字段不填：placeholder 是提示语（如「留空随机」），
    // 当真值透传会触发服务端 400（seed 教训）
    
  }
}

/** 字段名重映射：表单通用名 -> 批量接口字段名 */
const BATCH_FIELD_ALIASES: Record<string, string> = {
  clone_speaker_id: 'speaker_id',
}

// 任务栈：并行提交，每条结果独立跟踪
const { tasks, submitting, submitTask, dismiss } = useTaskStack()

async function submit() {
  if (!engine.value) return
  const values = formValues[activeMode.value] || {}
  const text = (values.text || '').trim()
  if (!text) {
    toast.show('请输入文本', true)
    return
  }

  const fd = new FormData()
  const endpoint = batchEnabled.value ? '/tts/batch/generate' : '/tasks/submit'
  let count = 1

  // 模式重映射（提交前的 mode 换算）：PilotTTS combined → 有情感选 emotion，否则 paralanguage
  // （对齐旧 pilottts.html：selectedEmotion ? 'emotion' : 'paralanguage'）
  let submitMode = activeMode.value
  if (engine.value.key === 'pilottts' && activeMode.value === 'combined') {
    submitMode = (values.emotion || '').trim() ? 'emotion' : 'paralanguage'
  }

  // Higgs TTS 3 control 模式：emotion/style/prosody/token_text 控制字段拼成前缀 token 进 text
  // （<|category:value|> 行内语法，服务端按纯文本转发；字段本身不再单独提交）
  const higgsControlFields = ['emotion', 'style', 'prosody', 'token_text']
  let finalText = text
  if (engine.value.key === 'higgs' && submitMode === 'control') {
    const tokens = higgsControlFields
      .map((f) => (values[f] || '').trim())
      .filter(Boolean)
    if (tokens.length) finalText = tokens.join(' ') + ' ' + text
  }

  if (batchEnabled.value) {
    count = Math.max(2, Math.min(100, Math.round(batchCount.value)))
    fd.append('batch_count', String(count))
  }
  fd.append('model', engine.value.key)
  fd.append('mode', submitMode)
  fd.append('text', finalText)

  for (const [k, v] of Object.entries(values)) {
    // __ 前缀是芯片控件的虚拟字段（__chips_xxx / __paralang_tags），不提交
    if (k.startsWith('__')) continue
    if (String(v).trim() === '' || k === 'text') continue
    // higgs control 字段已拼进 text，不再单独提交（服务端不识别这些键）
    if (engine.value.key === 'higgs' && submitMode === 'control' && higgsControlFields.includes(k)) continue
    // clone_speaker_id → speaker_id 重映射对单条/批量一律生效：
    // 引擎卡字段名是 clone_speaker_id（cosyvoice/voxcpm/omnivoice），
    // 后端 handler 只认 speaker_id——此前仅批量路径重映射，单条提交时
    // 参考音频被静默丢弃，克隆退化为随机音色（2026-12-05 排查 omnivoice 所见）
    const field = BATCH_FIELD_ALIASES[k] || k
    fd.append(field, v)
  }

  // speakersMulti 合并：__N 子键按顺序拼成逗号分隔（空槽=该说话人随机音色，用空占位保留位置）
  for (const f of currentFields.value) {
    if (f.type !== 'speakersMulti') continue
    const slots = f.slots || 2
    const parts: string[] = []
    for (let i = 1; i <= slots; i++) {
      parts.push((values[`${f.name}__${i}`] || '').trim())
    }
    // 尾部连续空槽直接省略（服务端按位置取前 N 个参考）
    while (parts.length && parts[parts.length - 1] === '') parts.pop()
    if (parts.length) fd.append(f.name, parts.join(','))
  }

  await submitTask(fd, {
    endpoint,
    queuedText: batchEnabled.value ? `⏳ 批量生成任务已提交（${count} 个）...` : '⏳ 任务已提交到队列...',
    doneToast: '音频生成完成！',
    processingText: '🔧 正在生成音频，请稍候...',
  })
}

async function downloadSelected(files: string[]) {
  try {
    const fd = new FormData()
    files.forEach((f) => fd.append('files', f))
    fd.append('zip_name', `${engine.value?.key}_batch_${Date.now()}.zip`)
    const resp = await apiFetch('/tts/batch/download-zip', { method: 'POST', body: fd, timeoutMs: Infinity })  // 打包下载，耗时随条数增长
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
    const blob = await resp.blob()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.download = `${engine.value?.key}_batch_${Date.now()}.zip`
    a.href = url
    a.click()
    URL.revokeObjectURL(url)
    toast.show(`已下载 ${files.length} 个音频的 ZIP 包`)
  } catch (e) {
    toast.show('下载失败: ' + (e instanceof Error ? e.message : String(e)), true)
  }
}
</script>

<template>
  <AppShell v-if="engine">
    <div class="engine-page fade-slide-up">
      <header class="page-header">
        <h1><span class="engine-emoji">{{ engine.emoji }}</span> <span class="gradient-text">{{ engine.name }}</span></h1>
        <p>{{ engine.description }}</p>
      </header>

      <!-- 使用指南（可折叠） -->
      <section class="usage-panel glass-card">
        <button class="usage-toggle" type="button" @click="showUsage = !showUsage">
          <span>📖 怎么用</span>
          <span class="usage-arrow" :class="{ folded: !showUsage }">▾</span>
        </button>
        <div v-show="showUsage" class="usage-body">
          <ol class="usage-steps">
            <li v-for="(s, i) in usage.steps" :key="i">{{ s }}</li>
          </ol>
          <ul v-if="usage.tips?.length" class="usage-tips">
            <li v-for="(t, i) in usage.tips" :key="i">💡 {{ t }}</li>
          </ul>
        </div>
      </section>

      <!-- 算法档案（可折叠）：设计思想 / 来源 / 特点 / 已知问题 -->
      <section v-if="engine.profile" class="usage-panel glass-card">
        <button class="usage-toggle" type="button" @click="showProfile = !showProfile">
          <span>🧬 关于 {{ engine.name }}</span>
          <span class="usage-arrow" :class="{ folded: !showProfile }">▾</span>
        </button>
        <div v-show="showProfile" class="usage-body profile-body">
          <div class="profile-grid">
            <div class="profile-item">
              <h4 class="profile-label">设计思想</h4>
              <p class="profile-text">{{ engine.profile.idea }}</p>
            </div>
            <div class="profile-item">
              <h4 class="profile-label">来源</h4>
              <p class="profile-text">
                {{ engine.profile.source }}
                <a
                  v-if="engine.profile.sourceUrl"
                  :href="engine.profile.sourceUrl"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="profile-link"
                  >↗ 论文 / 仓库</a
                >
              </p>
            </div>
            <div class="profile-item">
              <h4 class="profile-label">特点</h4>
              <ul class="profile-list">
                <li v-for="(f, i) in engine.profile.features" :key="i">{{ f }}</li>
              </ul>
            </div>
            <div v-if="engine.profile.issues?.length" class="profile-item">
              <h4 class="profile-label warn">已知问题</h4>
              <ul class="profile-list">
                <li v-for="(it, i) in engine.profile.issues" :key="i">{{ it }}</li>
              </ul>
            </div>
          </div>
        </div>
      </section>

      <div v-if="engine.modes.length > 1" class="mode-tabs">
        <button
          v-for="m in engine.modes"
          :key="m.value"
          class="mode-tab"
          :class="{ active: m.value === activeMode }"
          @click="activeMode = m.value"
        >
          {{ m.label }}
        </button>
      </div>

      <section class="form-card glass-card">
        <p v-if="currentModeDesc" class="mode-desc">{{ currentModeDesc }}</p>
        <EngineForm v-model="formValues[activeMode]" :fields="currentFields" />

        <!-- 批量抽卡 -->
        <div v-if="batchSupported" class="batch-row">
          <label class="batch-toggle">
            <input type="checkbox" v-model="batchEnabled" />
            <span class="toggle-slider"></span>
            <span class="toggle-label">🎯 批量生成</span>
          </label>
          <div v-if="batchEnabled" class="batch-count">
            <input
              v-model.number="batchCount"
              type="number"
              min="2"
              max="100"
            />
            <span class="batch-hint">生成数量（2-100，一次生成多个候选，从中挑选最满意的）</span>
          </div>
        </div>

        <div class="btn-row">
          <button class="btn-neon btn-generate" :disabled="submitting" @click="submit">
            <span v-if="submitting" class="spinner"></span>
            {{ submitting ? '提交中...' : batchEnabled ? '🎯 开始批量生成' : '🎙️ 生成语音' }}
          </button>
          <button type="button" class="btn-ghost btn-example" @click="fillExamples">📝 填入示例</button>
        </div>
      </section>

      <!-- 结果栈：每次提交一条，可并行 -->
      <TaskStack :tasks="tasks" :dismiss="dismiss" :batch-download="downloadSelected" />
    </div>
  </AppShell>

  <AppShell v-else>
    <div class="not-found">
      <h2>未找到引擎：{{ route.params.key }}</h2>
      <router-link :to="{ name: 'home' }">返回首页</router-link>
    </div>
  </AppShell>
</template>

<style scoped>
.engine-page {
  max-width: 860px;
  margin: 0 auto;
}

.page-header h1 {
  font-size: 1.6rem;
  margin-bottom: 4px;
}

.engine-emoji {
  font-size: 1.4rem;
}

.page-header p {
  color: var(--text-2);
  font-size: 0.92rem;
  margin-bottom: 20px;
}

/* 使用指南面板 */
.usage-panel {
  margin-bottom: 16px;
  padding: 0 18px;
  overflow: hidden;
}

.usage-toggle {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 13px 0;
  border: none;
  background: transparent;
  color: var(--text-1);
  font-size: 0.95rem;
  font-weight: 700;
  cursor: pointer;
}

.usage-arrow {
  color: var(--text-3);
  transition: transform 0.2s ease;
}
.usage-arrow.folded {
  transform: rotate(-90deg);
}

.usage-body {
  padding: 0 2px 15px;
  border-top: 1px solid var(--border-dim);
  padding-top: 13px;
}

.usage-steps {
  margin: 0 0 10px;
  padding-left: 22px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  color: var(--text-2);
  font-size: 0.88rem;
  line-height: 1.55;
}

.usage-steps li::marker {
  color: var(--neon-1);
  font-weight: 700;
}

.usage-tips {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 5px;
  color: var(--text-3);
  font-size: 0.82rem;
  line-height: 1.5;
}

/* ===== 算法档案面板 ===== */
.profile-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px 22px;
}

.profile-item {
  min-width: 0;
}

.profile-label {
  font-size: 0.78rem;
  font-weight: 700;
  color: var(--neon-3);
  text-transform: uppercase;
  letter-spacing: 0.06em;
  margin-bottom: 6px;
}

.profile-label.warn {
  color: var(--warn);
}

.profile-text {
  color: var(--text-2);
  font-size: 0.86rem;
  line-height: 1.6;
}

.profile-link {
  margin-left: 4px;
  color: var(--neon-1);
  font-size: 0.8rem;
  text-decoration: none;
  white-space: nowrap;
}
.profile-link:hover {
  text-decoration: underline;
  color: var(--neon-3);
}

.profile-list {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.profile-list li {
  position: relative;
  padding-left: 14px;
  color: var(--text-2);
  font-size: 0.85rem;
  line-height: 1.55;
}

.profile-list li::before {
  content: '';
  position: absolute;
  left: 0;
  top: 0.62em;
  width: 5px;
  height: 5px;
  border-radius: 2px;
  background: var(--neon-1);
  opacity: 0.7;
}

.profile-item:nth-child(4) .profile-list li::before {
  background: var(--warn);
}

@media (max-width: 720px) {
  .profile-grid {
    grid-template-columns: 1fr;
  }
}

.mode-tabs {
  display: flex;
  gap: 8px;
  margin-bottom: 16px;
  flex-wrap: wrap;
}

.mode-tab {
  padding: 9px 20px;
  border: 1px solid var(--border-mid);
  border-radius: 20px;
  background: rgba(var(--overlay-rgb), 0.03);
  color: var(--text-2);
  font-size: 0.9rem;
  cursor: pointer;
  transition: all 0.2s;
}

.mode-tab:hover {
  border-color: rgba(99, 102, 241, 0.5);
  color: var(--text-1);
}

.mode-tab.active {
  background: var(--accent-gradient);
  background-size: 200% 200%;
  border-color: transparent;
  color: white;
  font-weight: 600;
  box-shadow: 0 4px 16px rgba(99, 102, 241, 0.4);
}

.form-card {
  padding: 26px;
}

.mode-desc {
  font-size: 0.88rem;
  color: var(--text-3);
  margin-bottom: 16px;
}

/* 批量抽卡开关 */
.batch-row {
  margin-top: 18px;
  padding: 14px 16px;
  background: rgba(168, 85, 247, 0.06);
  border: 1px solid rgba(168, 85, 247, 0.25);
  border-radius: 12px;
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}

.batch-toggle {
  display: flex;
  align-items: center;
  gap: 10px;
  cursor: pointer;
  user-select: none;
}

.batch-toggle input {
  display: none;
}

.toggle-slider {
  width: 40px;
  height: 22px;
  background: var(--bg-4);
  border-radius: 12px;
  position: relative;
  transition: all 0.25s;
  border: 1px solid var(--border-mid);
}

.toggle-slider::after {
  content: '';
  position: absolute;
  top: 2px;
  left: 2px;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: var(--text-2);
  transition: all 0.25s;
}

.batch-toggle input:checked + .toggle-slider {
  background: var(--accent-gradient);
  border-color: transparent;
  box-shadow: 0 0 12px rgba(168, 85, 247, 0.5);
}

.batch-toggle input:checked + .toggle-slider::after {
  left: 20px;
  background: #fff;
}

.toggle-label {
  font-size: 0.92rem;
  font-weight: 600;
  color: var(--text-1);
}

.batch-count {
  display: flex;
  align-items: center;
  gap: 10px;
}

.batch-count input {
  width: 90px;
  padding: 8px 10px;
  font-size: 0.9rem;
}

.batch-hint {
  font-size: 0.78rem;
  color: var(--text-3);
}

.btn-generate {
  margin-top: 20px;
  width: 100%;
  font-size: 1.02rem;
  padding: 14px;
}

/* 结果栈渲染在 TaskStack 组件中 */

.not-found {
  text-align: center;
  padding: 80px 0;
  color: var(--text-2);
}

.not-found a {
  display: inline-block;
  margin-top: 12px;
  color: var(--neon-3);
}
.btn-row {
  display: flex;
  gap: 12px;
  align-items: center;
  flex-wrap: wrap;
}

.btn-example {
  flex: 0 0 auto;
}

</style>
