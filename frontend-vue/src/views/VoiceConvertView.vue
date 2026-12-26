<script setup lang="ts">
/**
 * 声音转换通用视图：MeanVC / Vevo / SeedVC 共用。
 * 流程：上传源音频 → 选目标（说话人 或 上传目标音频）→ /tasks/submit。
 * 各引擎参数差异通过路由 meta 传入（本文件内定义 VC_ENGINES 注册表）。
 */
import { ref, computed } from 'vue'
import { useRoute } from 'vue-router'
import AppShell from '@/components/AppShell.vue'
import AudioUpload from '@/components/AudioUpload.vue'
import TaskStack from '@/components/TaskStack.vue'
import { useTaskStack } from '@/composables/useTaskStack'
import { useToastStore } from '@/stores/toast'
import { loadSpeakers, speakers } from '@/api/speakers'
import { onMounted } from 'vue'

interface VcEngineMeta {
  model: string
  name: string
  emoji: string
  uploadSource: string
  uploadTarget: string
  /** 引擎专属数值参数：字段名 + label + 默认值 */
  params: { name: string; label: string; defaultValue: string; type?: string }[]
  supportsSpeakerTarget: boolean
}

const VC_ENGINES: Record<string, VcEngineMeta> = {
  meanvc: {
    model: 'meanvc',
    name: 'MeanVC',
    emoji: '🔄',
    uploadSource: '/tts/meanvc/upload-source',
    uploadTarget: '/tts/meanvc/upload-target',
    params: [{ name: 'steps', label: '转换步数', defaultValue: '20' }],
    supportsSpeakerTarget: true,
  },
  vevo: {
    model: 'vevo',
    name: 'Vevo',
    emoji: '🎭',
    uploadSource: '/tts/vevo/upload-source',
    uploadTarget: '/tts/vevo/upload-target',
    params: [{ name: 'flow_matching_steps', label: 'Flow Matching 步数', defaultValue: '16' }],
    supportsSpeakerTarget: true,
  },
  seedvc: {
    model: 'seedvc',
    name: 'SeedVC',
    emoji: '🌱',
    uploadSource: '/tts/seedvc/upload-source',
    uploadTarget: '/tts/seedvc/upload-target',
    params: [
      { name: 'diffusion_steps', label: '扩散步数', defaultValue: '30' },
      { name: 'length_adjust', label: '时长调整', defaultValue: '1.0' },
      { name: 'inference_cfg_rate', label: 'CFG Rate', defaultValue: '0.7' },
    ],
    supportsSpeakerTarget: true,
  },
  // ---- audio.cpp CPP 版（统一上传端点 + audio_path 字段） ----
  'audiocpp-rvc': {
    model: 'audiocpp_rvc',
    name: 'RVC (CPP)',
    emoji: '🎤',
    uploadSource: '/tts/audiocpp-vc/upload-source',
    uploadTarget: '/tts/audiocpp-vc/upload-source',
    params: [
      { name: 'semitone_shift', label: '升降调（半音）', defaultValue: '0' },
    ],
    supportsSpeakerTarget: true,
  },
  'audiocpp-seedvc': {
    model: 'audiocpp_seedvc',
    name: 'SeedVC (CPP)',
    emoji: '🌿',
    uploadSource: '/tts/audiocpp-vc/upload-source',
    uploadTarget: '/tts/audiocpp-vc/upload-source',
    params: [
      { name: 'num_inference_steps', label: '扩散步数', defaultValue: '30' },
    ],
    supportsSpeakerTarget: true,
  },
  'audiocpp-meanvc2': {
    model: 'audiocpp_meanvc2',
    name: 'MeanVC2 (CPP)',
    emoji: '💠',
    uploadSource: '/tts/audiocpp-vc/upload-source',
    uploadTarget: '/tts/audiocpp-vc/upload-source',
    params: [],
    supportsSpeakerTarget: true,
  },
  'audiocpp-tonecolorvc': {
    model: 'audiocpp_tonecolorvc',
    name: 'ToneColorVC (CPP)',
    emoji: '🎨',
    uploadSource: '/tts/audiocpp-vc/upload-source',
    uploadTarget: '/tts/audiocpp-vc/upload-source',
    params: [
      { name: 'temperature', label: '采样温度', defaultValue: '0.3' },
    ],
    supportsSpeakerTarget: true,
  },
  'audiocpp-vevo2': {
    model: 'audiocpp_vevo2',
    name: 'Vevo2 (CPP)',
    emoji: '🌀',
    uploadSource: '/tts/audiocpp-vc/upload-source',
    uploadTarget: '/tts/audiocpp-vc/upload-source',
    params: [],
    supportsSpeakerTarget: true,
  },
  // v0.9.7 新增：SoulX-Singer 歌声转换（源音频=演唱干声，目标=参考音色）
  'audiocpp-soulxsvc': {
    model: 'audiocpp_soulxsvc',
    name: 'SoulX-SVC',
    emoji: '🎤',
    uploadSource: '/tts/audiocpp-vc/upload-source',
    uploadTarget: '/tts/audiocpp-vc/upload-source',
    params: [
      { name: 'pitch_shift', label: '升降调（半音）', defaultValue: '0' },
      { name: 'auto_pitch_shift', label: '自动匹配音高（0/1）', defaultValue: '0' },
      { name: 'guidance_scale', label: '引导强度', defaultValue: '3' },
    ],
    supportsSpeakerTarget: true,
  },
}

const route = useRoute()
const toast = useToastStore()
const meta = computed(() => VC_ENGINES[route.params.key as string])
// audio.cpp 系 VC 引擎的输入统一走 read_wav_f32，非 WAV 会生成失败 → 上传端限 WAV
const isCppEngine = computed(() => (route.params.key as string)?.startsWith('audiocpp'))

const sourceAudio = ref<string | null>(null)
const targetTab = ref<'speaker' | 'audio'>('speaker')
const targetSpeaker = ref('')
const targetAudio = ref<string | null>(null)
const paramValues = ref<Record<string, string>>({})
for (const p of meta.value?.params ?? []) {
  paramValues.value[p.name] = p.defaultValue
}

onMounted(() => {
  if (meta.value?.supportsSpeakerTarget) loadSpeakers()
})

// 任务栈（与 EngineView 一致）：支持并行提交
const { tasks, submitting, submitTask, dismiss } = useTaskStack()

async function submit() {
  if (!meta.value) return
  if (!sourceAudio.value) {
    toast.show('请上传内容音频（源音频）', true)
    return
  }
  if (targetTab.value === 'speaker' && !targetSpeaker.value) {
    toast.show('请选择目标说话人', true)
    return
  }
  if (targetTab.value === 'audio' && !targetAudio.value) {
    toast.show('请上传目标音色参考音频', true)
    return
  }

  const fd = new FormData()
  fd.append('model', meta.value.model)
  fd.append('mode', 'convert')
  // task submit 要求 text 非空；音声转换无文本，用源音频名占位
  fd.append('text', `音声转换：${sourceAudio.value}`)
  fd.append('source_audio', sourceAudio.value)
  if (targetTab.value === 'speaker') {
    fd.append('speaker_id', targetSpeaker.value)
  } else {
    fd.append('target_audio', targetAudio.value!)
  }
  for (const [k, v] of Object.entries(paramValues.value)) {
    fd.append(k, v)
  }

  await submitTask(fd, {
    doneToast: '音频转换完成！',
    processingText: '🔧 正在转换，请稍候...',
  })
}
</script>

<template>
  <AppShell v-if="meta">
    <div class="vc-page">
      <header class="page-header">
        <h1>{{ meta.emoji }} {{ meta.name }}</h1>
        <p>上传源音频，选择目标音色（说话人预设或参考音频），提交转换任务</p>
      </header>

      <section class="form-card">
        <AudioUpload
          v-model="sourceAudio"
          label="内容音频（源音频）"
          :endpoint="meta.uploadSource"
          :wav-only="isCppEngine"
          help="提供语音内容的音频，转换时保留其内容与节奏"
        />

        <div class="target-section">
          <label class="section-label">目标音色</label>
          <div v-if="meta.supportsSpeakerTarget" class="target-tabs">
            <button :class="{ active: targetTab === 'speaker' }" @click="targetTab = 'speaker'">说话人预设</button>
            <button :class="{ active: targetTab === 'audio' }" @click="targetTab = 'audio'">参考音频</button>
          </div>

          <div v-if="targetTab === 'speaker'" class="speaker-select">
            <select v-model="targetSpeaker">
              <option value="">-- 请选择说话人 --</option>
              <option v-for="s in speakers" :key="s.id" :value="s.id">{{ s.name }}</option>
            </select>
          </div>
          <AudioUpload
            v-else
            v-model="targetAudio"
            label="目标音色参考音频"
            :endpoint="meta.uploadTarget"
            :wav-only="isCppEngine"
            help="提供目标音色样本，转换结果模仿此音色"
          />
        </div>

        <div class="params">
          <div v-for="p in meta.params" :key="p.name" class="param">
            <label :for="`p-${p.name}`">{{ p.label }}</label>
            <input :id="`p-${p.name}`" v-model="paramValues[p.name]" :type="p.type || 'number'" step="any" />
          </div>
        </div>

        <button class="btn-generate" :disabled="submitting" @click="submit">
          {{ submitting ? '提交中...' : `🔄 开始转换` }}
        </button>
      </section>

      <TaskStack :tasks="tasks" :dismiss="dismiss" />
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
  gap: 20px;
  padding: 24px;
  background: var(--bg-2);
  border-radius: 14px;
  box-shadow: var(--shadow-card);
}

.section-label {
  display: block;
  font-size: 0.9rem;
  font-weight: 600;
  color: var(--text-1);
}

.target-tabs {
  display: flex;
  gap: 8px;
  margin: 8px 0 12px;
}

.target-tabs button {
  padding: 7px 16px;
  border: 1px solid var(--border-mid);
  border-radius: 18px;
  background: var(--bg-2);
  color: var(--text-2);
  font-size: 0.88rem;
  cursor: pointer;
}

.target-tabs button.active {
  background: var(--accent-gradient);
  border-color: transparent;
  color: white;
  font-weight: 600;
}

.speaker-select select {
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  font-size: 0.95rem;
  background: var(--bg-3);
}

.params {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
  gap: 14px;
}

.param label {
  display: block;
  font-size: 0.85rem;
  font-weight: 600;
  color: var(--text-1);
  margin-bottom: 4px;
}

.param input {
  width: 100%;
  padding: 9px 12px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  font-size: 0.92rem;
  background: var(--bg-3);
}

.btn-generate {
  padding: 13px;
  border: none;
  border-radius: 10px;
  background: var(--accent-gradient);
  color: white;
  font-size: 1rem;
  font-weight: 700;
  cursor: pointer;
  transition: all 0.2s;
}

.btn-generate:hover:not(:disabled) {
  transform: translateY(-1px);
  box-shadow: 0 6px 18px rgba(99, 102, 241, 0.45);
}

.btn-generate:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.not-found {
  text-align: center;
  padding: 80px 0;
  color: var(--text-2);
}

.not-found a {
  display: inline-block;
  margin-top: 12px;
  color: var(--neon-1);
}
</style>
