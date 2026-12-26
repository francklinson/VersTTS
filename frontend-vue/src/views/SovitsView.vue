<script setup lang="ts">
/**
 * SoVITS：歌声转换（推理）+ 模型训练 双页签。
 * 转换走 /tasks/submit（对齐旧页 collectParams）；
 * 训练走 /tts/sovits/train/* 专属端点（upload/start/stop/resume/status）。
 */
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import AppShell from '@/components/AppShell.vue'
import AudioUpload from '@/components/AudioUpload.vue'
import TaskStack from '@/components/TaskStack.vue'
import { apiFetch } from '@/api/client'
import { useTaskStack } from '@/composables/useTaskStack'
import { useToastStore } from '@/stores/toast'

const toast = useToastStore()
const activeTab = ref<'convert' | 'train'>('convert')

// ============ 转换页签 ============
interface SovitsModel {
  name: string
  speakers: string[]
  diffusion?: boolean
  [key: string]: unknown
}

const models = ref<SovitsModel[]>([])
const selectedModelName = ref('')
const selectedSpeaker = ref('')
const sourceAudio = ref<string | null>(null)
const trans = ref('0')
const f0Predictor = ref('rmvpe')
const autoF0 = ref(false)
const shallowDiff = ref(false)
const kStep = ref('100')

const selectedModel = computed(() => models.value.find((m) => m.name === selectedModelName.value))

async function loadModels() {
  try {
    const resp = await apiFetch('/tts/sovits/models')
    const data = await resp.json()
    models.value = data.models || []
  } catch {
    // sovits 服务未启动时静默（503，apiFetch 已统一 warn）
  }
}

function onModelChange() {
  selectedSpeaker.value = ''
  if (!selectedModel.value?.diffusion) {
    shallowDiff.value = false
  }
}

// 任务栈：转换支持并行提交，每条结果独立跟踪
const { tasks, submitting, submitTask, dismiss } = useTaskStack()

async function submitConvert() {
  if (!sourceAudio.value) {
    toast.show('请上传源音频', true)
    return
  }
  if (!selectedModel.value) {
    toast.show('请选择转换模型（没有模型请先训练）', true)
    return
  }
  if (!selectedSpeaker.value) {
    toast.show('请选择模型内说话人', true)
    return
  }

  const fd = new FormData()
  fd.append('model', 'sovits')
  fd.append('mode', 'convert')
  // task submit 要求 text 非空；歌声转换无文本，用源音频名占位
  fd.append('text', `歌声转换：${sourceAudio.value}`)
  fd.append('source_audio', sourceAudio.value)
  fd.append('model_name', selectedModel.value.name)
  fd.append('speaker', selectedSpeaker.value)
  fd.append('trans', trans.value)
  fd.append('f0_predictor', f0Predictor.value)
  fd.append('auto_predict_f0', String(autoF0.value))
  fd.append('shallow_diffusion', String(shallowDiff.value))
  fd.append('k_step', shallowDiff.value ? kStep.value : '100')

  await submitTask(fd, {
    doneToast: '歌声转换完成！',
    processingText: '🔧 正在转换，请稍候...',
  })
}

// ============ 训练页签 ============
const trainName = ref('')
const trainSpeaker = ref('')
const trainEpochs = ref('200')
const trainBatch = ref('8')
const trainDiff = ref(true)
const trainF0 = ref('rmvpe')

const uploading = ref(false)
const uploadedCount = ref(0)
const trainState = ref<{
  state?: string
  train_name?: string
  epoch?: number
  total_epochs?: number
  loss?: number
  error?: string
  log_tail?: string
}>({})
const trainBusy = computed(() =>
  ['preprocessing', 'training', 'training_diffusion'].includes(trainState.value.state || '')
)

async function uploadTrainFiles(files: FileList) {
  if (!files?.length) return
  if (!/^[a-zA-Z0-9_-]+$/.test(trainName.value)) {
    toast.show('请先填写训练名（仅字母数字-_）', true)
    return
  }
  if (!/^[a-zA-Z0-9_-]+$/.test(trainSpeaker.value)) {
    toast.show('请先填写说话人名（仅字母数字-_）', true)
    return
  }
  uploading.value = true
  try {
    const fd = new FormData()
    fd.append('train_name', trainName.value)
    fd.append('speaker', trainSpeaker.value)
    for (const f of files) fd.append('files', f)
    const resp = await apiFetch('/tts/sovits/train/upload', { method: 'POST', body: fd })
    const data = await resp.json()
    if (data.success) {
      uploadedCount.value += data.saved
      toast.show(`训练音频上传完成（${data.saved} 个文件已保存）`)
    } else {
      throw new Error(data.detail || '上传失败')
    }
  } catch (e) {
    toast.show('上传训练音频失败: ' + (e instanceof Error ? e.message : String(e)), true)
  } finally {
    uploading.value = false
  }
}

async function trainAction(action: 'start' | 'stop' | 'resume') {
  if (action === 'start' && !/^[a-zA-Z0-9_-]+$/.test(trainName.value)) {
    toast.show('训练名仅允许字母数字-_', true)
    return
  }
  try {
    const fd = new FormData()
    if (action !== 'stop') {
      fd.append('train_name', trainName.value)
      fd.append('epochs', trainEpochs.value)
      fd.append('batch_size', trainBatch.value)
      fd.append('fp16', 'true')
      fd.append('use_diffusion', String(trainDiff.value))
      fd.append('f0_predictor', trainF0.value)
    }
    const resp = await apiFetch(`/tts/sovits/train/${action}`, { method: 'POST', body: fd })
    const data = await resp.json()
    if (data.success) {
      toast.show(action === 'start' ? `训练 ${trainName.value} 已启动` : action === 'stop' ? '训练已停止' : '续训已启动')
      loadTrainStatus()
      if (action === 'start') setTimeout(loadModels, 3000)
    } else {
      throw new Error(data.detail || data.message || '操作失败')
    }
  } catch (e) {
    toast.show('操作失败: ' + (e instanceof Error ? e.message : String(e)), true)
  }
}

async function loadTrainStatus() {
  try {
    const resp = await apiFetch('/tts/sovits/train/status')
    const data = await resp.json()
    trainState.value = data.train || {}
  } catch {
    // sovits 服务未启动时静默（apiFetch 已统一 warn）
  }
}

let trainTimer: ReturnType<typeof setTimeout> | null = null
function scheduleTrainPoll() {
  const delay = trainBusy.value ? 5000 : 15000
  trainTimer = setTimeout(async () => {
    await loadTrainStatus()
    // 训练完成后刷新模型列表
    if (trainState.value.state === 'completed') loadModels()
    scheduleTrainPoll()
  }, delay)
}

onMounted(() => {
  loadModels()
  loadTrainStatus()
  scheduleTrainPoll()
})

onBeforeUnmount(() => {
  if (trainTimer) clearTimeout(trainTimer)
})
</script>

<template>
  <AppShell>
    <div class="sovits-page">
      <header class="page-header">
        <h1>🎶 SoVITS 歌声转换</h1>
        <p>上传歌声/语音，用训练好的模型转换音色；或上传数据训练自己的模型</p>
      </header>

      <div class="tab-bar">
        <button :class="{ active: activeTab === 'convert' }" @click="activeTab = 'convert'">🎤 歌声转换</button>
        <button :class="{ active: activeTab === 'train' }" @click="activeTab = 'train'">🎓 模型训练</button>
      </div>

      <!-- ============ 转换页签 ============ -->
      <section v-if="activeTab === 'convert'" class="form-card">
        <p v-if="!models.length" class="warn">
          ⚠️ 未获取到模型列表——so-vits-svc 服务可能未启动（./start_server.sh start-sovits），或还没有训练过模型
        </p>

        <AudioUpload
          v-model="sourceAudio"
          label="源音频"
          endpoint="/tts/sovits/upload-source"
          help="要转换的歌声/语音"
        />

        <div class="params-grid">
          <div class="field">
            <label for="modelSelect">转换模型</label>
            <select id="modelSelect" v-model="selectedModelName" @change="onModelChange">
              <option value="">-- 请选择模型 --</option>
              <option v-for="m in models" :key="m.name" :value="m.name">{{ m.name }}</option>
            </select>
          </div>

          <div class="field">
            <label for="speakerSelect">模型内说话人</label>
            <select id="speakerSelect" v-model="selectedSpeaker">
              <option value="">-- 请选择 --</option>
              <option v-for="s in selectedModel?.speakers || []" :key="s" :value="s">{{ s }}</option>
            </select>
          </div>

          <div class="field">
            <label for="trans">变调（半音）</label>
            <input id="trans" v-model="trans" type="number" step="1" placeholder="0" />
          </div>

          <div class="field">
            <label for="f0Predictor">F0 预测器</label>
            <select id="f0Predictor" v-model="f0Predictor">
              <option value="rmvpe">rmvpe（推荐）</option>
              <option value="crepe">crepe</option>
              <option value="pm">pm</option>
            </select>
          </div>
        </div>

        <div class="check-row">
          <label class="check">
            <input v-model="autoF0" type="checkbox" />
            自动预测 F0（源为人声时建议开启）
          </label>
          <label class="check" :class="{ disabled: !selectedModel?.diffusion }">
            <input v-model="shallowDiff" type="checkbox" :disabled="!selectedModel?.diffusion" />
            浅扩散{{ selectedModel && !selectedModel.diffusion ? '（此模型不含扩散分量）' : '' }}
          </label>
          <div v-if="shallowDiff" class="field inline">
            <label for="kStep">K Step</label>
            <input id="kStep" v-model="kStep" type="number" min="1" max="100" />
          </div>
        </div>

        <button class="btn-generate" :disabled="submitting" @click="submitConvert">
          {{ submitting ? '提交中...' : '🎶 开始转换' }}
        </button>

        <TaskStack :tasks="tasks" :dismiss="dismiss" />
      </section>

      <!-- ============ 训练页签 ============ -->
      <section v-if="activeTab === 'train'" class="form-card">
        <div class="params-grid">
          <div class="field">
            <label for="trainName">训练名（即产出模型名）</label>
            <input id="trainName" v-model="trainName" type="text" placeholder="如: my-voice" />
          </div>
          <div class="field">
            <label for="trainSpeaker">说话人名</label>
            <input id="trainSpeaker" v-model="trainSpeaker" type="text" placeholder="如: singer-a" />
          </div>
          <div class="field">
            <label for="trainEpochs">训练轮数</label>
            <input id="trainEpochs" v-model="trainEpochs" type="number" min="10" max="2000" />
          </div>
          <div class="field">
            <label for="trainBatch">Batch Size</label>
            <input id="trainBatch" v-model="trainBatch" type="number" min="1" max="32" />
          </div>
          <div class="field">
            <label for="trainF0">F0 预测器</label>
            <select id="trainF0" v-model="trainF0">
              <option value="rmvpe">rmvpe（推荐）</option>
              <option value="crepe">crepe</option>
            </select>
          </div>
          <label class="check self-end">
            <input v-model="trainDiff" type="checkbox" />
            训练扩散分量（支持浅扩散推理）
          </label>
        </div>

        <div class="upload-block">
          <label class="upload-label">训练音频（可多选，wav/mp3 等常见格式）</label>
          <label class="upload-trigger" :class="{ busy: uploading }">
            <input type="file" multiple accept="audio/*" @change="(e) => uploadTrainFiles((e.target as HTMLInputElement).files!)" />
            <template v-if="uploading">⏳ 上传中...</template>
            <template v-else-if="uploadedCount">📁 继续上传（已保存 {{ uploadedCount }} 个）</template>
            <template v-else>📁 点击选择训练音频文件</template>
          </label>
        </div>

        <div class="train-actions">
          <button class="btn-generate" :disabled="trainBusy" @click="trainAction('start')">🚀 启动训练</button>
          <button v-if="trainBusy" class="btn-generate danger" @click="trainAction('stop')">⏹ 停止训练</button>
          <button v-if="!trainBusy && trainState.train_name" class="btn-generate" @click="trainAction('resume')">▶ 续训</button>
        </div>

        <div v-if="trainState.state && trainState.state !== 'idle'" class="train-status">
          <p v-if="trainBusy" class="status-line run">
            ⏳ {{ trainState.train_name }} —
            {{ trainState.state === 'preprocessing' ? '预处理' : `Epoch ${trainState.epoch || '?'}/${trainState.total_epochs || '?'}` }}
            <template v-if="trainState.loss">，Loss {{ trainState.loss }}</template>
          </p>
          <p v-else-if="trainState.state === 'completed'" class="status-line ok">
            ✅ {{ trainState.train_name }} 训练完成！切换到「🎤 歌声转换」页签即可使用
          </p>
          <p v-else-if="trainState.state === 'failed'" class="status-line err">
            ❌ {{ trainState.train_name }} 训练失败：{{ trainState.error || '未知错误' }}
          </p>
          <p v-else class="status-line">ℹ️ {{ trainState.train_name }} — {{ trainState.state }}</p>
          <pre v-if="trainState.log_tail" class="log-box">{{ trainState.log_tail }}</pre>
        </div>
      </section>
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
  margin-bottom: 16px;
}

.tab-bar {
  display: flex;
  gap: 8px;
  margin-bottom: 16px;
}

.tab-bar button {
  padding: 9px 20px;
  border: 1px solid var(--border-mid);
  border-radius: 20px;
  background: var(--bg-2);
  color: var(--text-2);
  font-size: 0.92rem;
  cursor: pointer;
}

.tab-bar button.active {
  background: linear-gradient(135deg, #a855f7 0%, #6366f1 100%);
  border-color: transparent;
  color: #fff;
  font-weight: 700;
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

.warn {
  padding: 10px 14px;
  background: rgba(251, 191, 36, 0.1);
  color: var(--warn);
  border-radius: 8px;
  font-size: 0.88rem;
}

.params-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 14px;
}

.field label {
  display: block;
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--text-1);
  margin-bottom: 5px;
}

.field input,
.field select {
  width: 100%;
  padding: 9px 12px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  font-size: 0.92rem;
  background: var(--bg-3);
}

.field.inline {
  display: flex;
  gap: 10px;
  align-items: center;
}

.field.inline input {
  width: 90px;
}

.self-end {
  align-self: end;
  padding-bottom: 10px;
}

.check-row {
  display: flex;
  gap: 20px;
  flex-wrap: wrap;
  align-items: center;
}

.check {
  display: flex;
  gap: 8px;
  align-items: center;
  font-size: 0.9rem;
  color: var(--text-2);
  cursor: pointer;
}

.check.disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.btn-generate {
  padding: 13px;
  border: none;
  border-radius: 10px;
  background: linear-gradient(135deg, #a855f7 0%, #6366f1 100%);
  color: #fff;
  font-size: 1rem;
  font-weight: 700;
  cursor: pointer;
  transition: all 0.2s;
}

.btn-generate.danger {
  background: linear-gradient(135deg, #f43f5e 0%, #ec4899 100%);
  color: #fff;
}

.btn-generate:hover:not(:disabled) {
  transform: translateY(-1px);
}

.btn-generate:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.upload-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.upload-label {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--text-1);
}

.upload-trigger {
  border: 2px dashed #c3cad9;
  border-radius: 10px;
  padding: 20px;
  text-align: center;
  cursor: pointer;
  color: var(--text-2);
  font-size: 0.92rem;
  background: var(--bg-3);
  transition: border-color 0.2s;
}

.upload-trigger.busy {
  border-color: var(--neon-1);
}

.upload-trigger input[type='file'] {
  display: none;
}

.train-actions {
  display: flex;
  gap: 12px;
}

.train-actions .btn-generate {
  flex: 1;
}

.train-status {
  border-top: 1px solid #f0f0f0;
  padding-top: 14px;
}

.status-line {
  font-size: 0.92rem;
  margin-bottom: 8px;
}

.status-line.run {
  color: var(--warn);
}

.status-line.ok {
  color: var(--ok);
}

.status-line.err {
  color: var(--err);
}

.log-box {
  max-height: 220px;
  overflow-y: auto;
  background: var(--bg-3);
  color: #cdd6f4;
  padding: 12px;
  border-radius: 8px;
  font-size: 0.78rem;
  line-height: 1.5;
  white-space: pre-wrap;
}
</style>
