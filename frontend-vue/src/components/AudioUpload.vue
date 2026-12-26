<script setup lang="ts">
/**
 * 音频上传控件：点击/拖拽选择文件 → POST 到引擎专属上传端点 → 拿到服务器路径。
 * 声音转换类（meanvc/vevo/seedvc/sovits/fireredtts3）共用。
 */
import { ref } from 'vue'
import { apiFetch } from '@/api/client'
import { useToastStore } from '@/stores/toast'

const props = defineProps<{
  label: string
  /** 上传端点，如 /tts/meanvc/upload-source */
  endpoint: string
  help?: string
  /** 限制仅 WAV：audio.cpp 引擎的输入只读 WAV（read_wav_f32），非 WAV 落地后生成必失败 */
  wavOnly?: boolean
}>()

/** v-model：上传后的服务器路径（null 表示未上传） */
const model = defineModel<string | null>({ required: true })

const toast = useToastStore()
const uploading = ref(false)
const fileName = ref('')
const dragging = ref(false)

async function upload(file: File) {
  if (props.wavOnly) {
    const okWav = file.type === 'audio/wav' || file.type === 'audio/x-wav' || /\.wav$/i.test(file.name)
    if (!okWav) {
      toast.show('该引擎仅支持 WAV 格式（16bit/32bit PCM），请先转换后再上传', true)
      return
    }
  } else {
    const okType = file.type.startsWith('audio/') || /\.(wav|mp3|m4a|flac|ogg|aac)$/i.test(file.name)
    if (!okType) {
      toast.show('请上传音频文件（wav/mp3 等）', true)
      return
    }
  }
  uploading.value = true
  try {
    const fd = new FormData()
    fd.append('file', file)
    const resp = await apiFetch(props.endpoint, { method: 'POST', body: fd })
    const data = await resp.json()
    if (data.success) {
      model.value = data.path
      fileName.value = file.name
      toast.show('音频上传完成')
    } else {
      throw new Error(data.detail || '上传失败')
    }
  } catch (e) {
    toast.show('上传音频失败: ' + (e instanceof Error ? e.message : String(e)), true)
  } finally {
    uploading.value = false
  }
}

function onDrop(e: DragEvent) {
  dragging.value = false
  const file = e.dataTransfer?.files?.[0]
  if (file) upload(file)
}
</script>

<template>
  <div class="upload-field">
    <label>{{ label }}</label>
    <div
      class="upload-area"
      :class="{ 'has-file': !!model, dragging }"
      @dragover.prevent="dragging = true"
      @dragleave="dragging = false"
      @drop="onDrop"
    >
      <label class="upload-trigger">
        <input type="file" :accept="wavOnly ? '.wav,audio/wav,audio/x-wav' : 'audio/*'" @change="(e) => (e.target as HTMLInputElement).files?.[0] && upload((e.target as HTMLInputElement).files![0])" />
        <template v-if="uploading">⏳ 上传中...</template>
        <template v-else-if="model">✅ 已上传: {{ fileName }}</template>
        <template v-else>📁 点击或拖拽音频文件到此处上传</template>
      </label>
    </div>
    <p v-if="help" class="help">{{ help }}</p>
  </div>
</template>

<style scoped>
.upload-field {
  grid-column: 1 / -1;
}

label {
  display: block;
  font-size: 0.9rem;
  font-weight: 600;
  color: var(--text-2);
  margin-bottom: 6px;
}

.upload-area {
  border: 2px dashed var(--border-mid);
  border-radius: var(--radius-ctl);
  padding: 24px;
  text-align: center;
  background: var(--bg-3);
  transition: all 0.2s;
  cursor: pointer;
}

.upload-area.dragging {
  border-color: var(--neon-1);
  background: rgba(99, 102, 241, 0.06);
  box-shadow: inset 0 0 30px rgba(99, 102, 241, 0.08);
}

.upload-area.has-file {
  border-color: var(--ok);
  border-style: solid;
  background: rgba(52, 211, 153, 0.05);
}

.upload-trigger {
  cursor: pointer;
  font-weight: 500;
  color: var(--text-2);
  font-size: 0.92rem;
}

.upload-trigger input[type='file'] {
  display: none;
}

.help {
  margin-top: 4px;
  font-size: 0.8rem;
  color: var(--text-3);
}
</style>
