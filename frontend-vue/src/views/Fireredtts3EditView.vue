<script setup lang="ts">
/**
 * FireRedTTS3 语义/声学编辑：上传待编辑音频 + 编辑指令 → /tasks/submit。
 * 对齐旧页 collectParams 的 semantic_edit / acoustic_edit 分支。
 */
import { ref } from 'vue'
import AppShell from '@/components/AppShell.vue'
import AudioUpload from '@/components/AudioUpload.vue'
import TaskStack from '@/components/TaskStack.vue'
import { useTaskStack } from '@/composables/useTaskStack'
import { useToastStore } from '@/stores/toast'

const toast = useToastStore()

const editMode = ref<'semantic_edit' | 'acoustic_edit'>('semantic_edit')
const editAudio = ref<string | null>(null)
const instruction = ref('')
const fallbackText = ref('')
const nTimesteps = ref('64')
const stopThreshold = ref('0.4')

const { tasks, submitting, submitTask, dismiss } = useTaskStack()

async function submit() {
  if (!editAudio.value) {
    toast.show('请上传待编辑音频', true)
    return
  }
  const instr = instruction.value.trim() || fallbackText.value.trim()
  if (!instr) {
    toast.show('请输入编辑指令', true)
    return
  }

  const fd = new FormData()
  fd.append('model', 'fireredtts3')
  fd.append('mode', editMode.value)
  fd.append('text', fallbackText.value.trim() || instr)
  fd.append('edit_instruction', instr)
  fd.append('edit_audio', editAudio.value)
  fd.append('n_timesteps', nTimesteps.value)
  fd.append('stop_threshold', stopThreshold.value)

  await submitTask(fd, {
    doneToast: '音频编辑完成！',
    processingText: '🔧 正在编辑音频，请稍候...',
  })
}
</script>

<template>
  <AppShell>
    <div class="edit-page">
      <header class="page-header">
        <h1>✏️ FireRedTTS3 音频编辑</h1>
        <p>上传音频并用自然语言指令进行语义编辑（改词）或声学编辑（音色/语速/情感）</p>
      </header>

      <section class="form-card">
        <div class="mode-tabs">
          <button :class="{ active: editMode === 'semantic_edit' }" @click="editMode = 'semantic_edit'">
            语义编辑
          </button>
          <button :class="{ active: editMode === 'acoustic_edit' }" @click="editMode = 'acoustic_edit'">
            声学编辑
          </button>
        </div>

        <p v-if="editMode === 'semantic_edit'" class="mode-desc">
          语义编辑：修改音频中的部分内容（替换词句），其余保持不变
        </p>
        <p v-else class="mode-desc">
          声学编辑：调整音色、语速、情感等声学属性，不改变内容
        </p>

        <AudioUpload
          v-model="editAudio"
          label="待编辑音频"
          endpoint="/tts/fireredtts3/upload-audio"
          help="wav/mp3 等常见音频格式"
        />

        <div class="field">
          <label for="instruction">编辑指令</label>
          <textarea
            id="instruction"
            v-model="instruction"
            rows="3"
            :placeholder="editMode === 'semantic_edit' ? '如：把「今天天气很好」改成「明天天气很好」' : '如：换成低沉的男声，语速放慢，语气温柔'"
          ></textarea>
          <p class="help">指令留空时使用下方备用文本</p>
        </div>

        <div class="field">
          <label for="fallbackText">备用文本（可选）</label>
          <textarea
            id="fallbackText"
            v-model="fallbackText"
            rows="2"
            placeholder="音频的原文内容，有助于提升编辑准确性"
          ></textarea>
        </div>

        <div class="param-row">
          <div class="param">
            <label for="nTimesteps">推理步数</label>
            <input id="nTimesteps" v-model="nTimesteps" type="number" min="16" max="256" step="8" />
          </div>
          <div class="param">
            <label for="stopThreshold">停止阈值</label>
            <input id="stopThreshold" v-model="stopThreshold" type="number" min="0.1" max="1" step="0.05" />
          </div>
        </div>

        <button class="btn-generate" :disabled="submitting" @click="submit">
          {{ submitting ? '提交中...' : '✏️ 开始编辑' }}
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

.mode-tabs {
  display: flex;
  gap: 8px;
}

.mode-tabs button {
  padding: 8px 18px;
  border: 1px solid var(--border-mid);
  border-radius: 20px;
  background: var(--bg-2);
  color: var(--text-2);
  font-size: 0.9rem;
  cursor: pointer;
}

.mode-tabs button.active {
  background: linear-gradient(135deg, #ff512f 0%, #dd2476 100%);
  border-color: transparent;
  color: white;
  font-weight: 600;
}

.mode-desc {
  font-size: 0.86rem;
  color: var(--text-3);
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
input:focus {
  outline: none;
  border-color: #ff512f;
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
  background: linear-gradient(135deg, #ff512f 0%, #dd2476 100%);
  color: white;
  font-size: 1rem;
  font-weight: 700;
  cursor: pointer;
  transition: all 0.2s;
}

.btn-generate:hover:not(:disabled) {
  transform: translateY(-1px);
}

.btn-generate:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

@media (max-width: 640px) {
  .param-row {
    grid-column: 1fr;
    grid-template-columns: 1fr;
  }
}
</style>
