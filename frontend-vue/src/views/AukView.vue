<script setup lang="ts">
/**
 * AuK 音频工具箱：19 种模式，分组展示。
 * 数据驱动：AUK_GROUPS 注册表定义每个模式的 UI（上传/说话人/文本/分段选择/数值）与提交契约。
 * 对齐旧页 GROUP_MODES + collectParams 的 instruction_params JSON 拼装。
 */
import { ref, computed, reactive } from 'vue'
import AppShell from '@/components/AppShell.vue'
import AudioUpload from '@/components/AudioUpload.vue'
import TaskStack from '@/components/TaskStack.vue'
import { useTaskStack } from '@/composables/useTaskStack'
import { useToastStore } from '@/stores/toast'
import { loadSpeakers, speakers } from '@/api/speakers'
import { onMounted } from 'vue'

/** 模式控件类型 */
type AukWidget =
  | { kind: 'upload'; key: string; label: string; help?: string }
  | { kind: 'text'; key: string; label: string; placeholder?: string; textarea?: boolean; required?: boolean }
  | { kind: 'speakers'; key: string; label: string; required?: boolean }
  | { kind: 'seg'; key: string; label: string; options: { value: string; label: string }[] }
  | { kind: 'number'; key: string; label: string; defaultValue: string }

interface AukMode {
  id: string
  label: string
  /** source_audio 字段名（多数模式直接用 mode id 做 key） */
  uploadKey?: string
  /** 任务 text 占位文案 */
  textLabel: string
  /** instruction_params 的生成：widgets 值 → instr 对象 */
  widgets: AukWidget[]
  /** instr 构造器（缺省按 widgets 的 key 平铺） */
  buildInstr?: (v: Record<string, string>) => Record<string, string>
  /** text 字段的定制生成（缺省用 textLabel） */
  buildText?: (v: Record<string, string>) => string
}

interface AukGroup {
  id: string
  label: string
  modes: AukMode[]
}

const AUK_GROUPS: AukGroup[] = [
  {
    id: 'gen',
    label: '🎙️ 生成',
    modes: [
      {
        id: 'zeroshot_tts',
        label: '零样本克隆',
        textLabel: '请输入合成文本',
        widgets: [
          { kind: 'speakers', key: 'speaker_id', label: '克隆说话人（二选一）', required: true },
          { kind: 'upload', key: 'ref_audio', label: '参考音频（二选一）' },
          { kind: 'text', key: 'gen_text', label: '合成文本', textarea: true, required: true },
        ],
        buildInstr: (v) => ({ text: v.gen_text }),
        buildText: (v) => v.gen_text.slice(0, 50),
      },
      {
        id: 'instruct_tts',
        label: '音色描述合成',
        textLabel: '请输入合成文本',
        widgets: [
          { kind: 'text', key: 'voice_description', label: '音色描述', placeholder: '如：一个温柔的中年女声', required: true },
          { kind: 'text', key: 'gen_text', label: '合成文本', textarea: true, required: true },
        ],
        buildInstr: (v) => ({ voice_description: v.voice_description, text: v.gen_text }),
        buildText: (v) => v.gen_text.slice(0, 50),
      },
    ],
  },
  {
    id: 'content',
    label: '✍️ 内容编辑',
    modes: [
      {
        id: 'content_edit',
        label: '内容改词',
        textLabel: 'AuK内容改词',
        uploadKey: 'content_edit',
        widgets: [
          { kind: 'text', key: 'original_text', label: '原句', required: true },
          { kind: 'text', key: 'new_text', label: '新句', required: true },
        ],
        buildInstr: (v) => ({ original_text: v.original_text, new_text: v.new_text }),
        buildText: (v) => `改词:${v.original_text}→${v.new_text}`.slice(0, 50),
      },
      {
        id: 'lyric_edit',
        label: '歌词改写',
        textLabel: 'AuK歌词改写',
        uploadKey: 'lyric_edit',
        widgets: [
          { kind: 'text', key: 'original_lyric', label: '原歌词', required: true },
          { kind: 'text', key: 'new_lyric', label: '新歌词', required: true },
        ],
        buildInstr: (v) => ({ original_lyric: v.original_lyric, new_lyric: v.new_lyric }),
        buildText: (v) => `歌词改写:${v.original_lyric}→${v.new_lyric}`.slice(0, 50),
      },
    ],
  },
  {
    id: 'acoustic',
    label: '🎚️ 声学编辑',
    modes: [
      {
        id: 'pitch_edit',
        label: '音调',
        textLabel: 'AuK音调调整',
        uploadKey: 'pitch_edit',
        widgets: [
          {
            kind: 'seg',
            key: 'direction',
            label: '方向',
            options: [
              { value: 'up', label: '升高' },
              { value: 'down', label: '降低' },
            ],
          },
          { kind: 'seg', key: 'semitones', label: '半音数', options: [
            { value: '1', label: '1' }, { value: '2', label: '2' }, { value: '3', label: '3' },
            { value: '4', label: '4' }, { value: '5', label: '5' }, { value: '6', label: '6' },
          ] },
        ],
        buildInstr: (v) => ({ direction: v.direction, semitones: v.semitones }),
      },
      {
        id: 'speed_edit',
        label: '语速',
        textLabel: 'AuK语速调整',
        uploadKey: 'speed_edit',
        widgets: [
          { kind: 'seg', key: 'speed', label: '倍速', options: [
            { value: '0.75', label: '0.75x' }, { value: '1.25', label: '1.25x' }, { value: '1.5', label: '1.5x' },
            { value: '2', label: '2x' },
          ] },
        ],
        buildInstr: (v) => ({ speed: v.speed }),
      },
      {
        id: 'volume_edit',
        label: '音量',
        textLabel: 'AuK音量调整',
        uploadKey: 'volume_edit',
        widgets: [
          { kind: 'seg', key: 'direction', label: '方向', options: [
            { value: 'up', label: '增大' }, { value: 'down', label: '减小' },
          ] },
          { kind: 'seg', key: 'decibels', label: '分贝', options: [
            { value: '3', label: '3dB' }, { value: '6', label: '6dB' }, { value: '10', label: '10dB' },
          ] },
        ],
        buildInstr: (v) => ({ direction: v.direction, decibels: v.decibels }),
      },
    ],
  },
  {
    id: 'para',
    label: '🎭 副语言',
    modes: [
      {
        id: 'emotion_edit',
        label: '情感',
        textLabel: 'AuK情感转换',
        uploadKey: 'emotion_edit',
        widgets: [
          { kind: 'seg', key: 'emotion', label: '目标情感', options: [
            { value: 'happy', label: '开心' }, { value: 'sad', label: '悲伤' }, { value: 'angry', label: '生气' },
            { value: 'surprised', label: '惊讶' }, { value: 'fearful', label: '恐惧' }, { value: 'disgusted', label: '厌恶' },
          ] },
        ],
        buildInstr: (v) => ({ emotion: v.emotion }),
        buildText: (v) => `AuK情感转换:${v.emotion}`,
      },
      {
        id: 'timbre_edit',
        label: '音色转换',
        textLabel: 'AuK音色转换',
        uploadKey: 'timbre_edit',
        widgets: [
          { kind: 'text', key: 'timbre_description', label: '目标音色描述', textarea: true, required: true },
        ],
        buildInstr: (v) => ({ timbre_description: v.timbre_description }),
      },
      {
        id: 'deaccent',
        label: '去口音',
        textLabel: 'AuK去方言口音',
        uploadKey: 'deaccent',
        widgets: [],
      },
      {
        id: 'nonverbal_remove',
        label: '删非言语声',
        textLabel: 'AuK删非言语声',
        uploadKey: 'nonverbal_remove',
        widgets: [
          { kind: 'seg', key: 'sound_type', label: '声音类型', options: [
            { value: 'laughter', label: '笑声' }, { value: 'breath', label: '呼吸声' },
            { value: 'cough', label: '咳嗽' }, { value: 'filler', label: '语气词' },
          ] },
        ],
        buildInstr: (v) => ({ sound_type: v.sound_type }),
      },
      {
        id: 'nonverbal_add',
        label: '加非言语声',
        textLabel: 'AuK加非言语声',
        uploadKey: 'nonverbal_add',
        widgets: [
          { kind: 'seg', key: 'sound_type', label: '声音类型', options: [
            { value: 'laughter', label: '笑声' }, { value: 'breath', label: '呼吸声' },
            { value: 'cough', label: '咳嗽' },
          ] },
          { kind: 'seg', key: 'position', label: '插入位置', options: [
            { value: 'start', label: '开头' }, { value: 'middle', label: '中间' }, { value: 'end', label: '结尾' },
          ] },
        ],
        buildInstr: (v) => ({ sound_type: v.sound_type, position: v.position }),
      },
      {
        id: 'whisper_to_normal',
        label: '耳语→正常',
        textLabel: 'AuK耳语转正常',
        uploadKey: 'whisper_to_normal',
        widgets: [],
      },
      {
        id: 'normal_to_whisper',
        label: '正常→耳语',
        textLabel: 'AuK正常转耳语',
        uploadKey: 'normal_to_whisper',
        widgets: [],
      },
    ],
  },
  {
    id: 'enhance',
    label: '✨ 增强',
    modes: [
      {
        id: 'speech_enhance',
        label: '语音增强',
        textLabel: 'AuK语音增强',
        uploadKey: 'speech_enhance',
        widgets: [
          { kind: 'seg', key: 'enhance_mode', label: '增强模式', options: [
            { value: 'denoise', label: '降噪' }, { value: 'restore', label: '音质修复' },
          ] },
          { kind: 'seg', key: 'issue_type', label: '问题类型（音质修复时）', options: [
            { value: 'reverb', label: '混响' }, { value: 'clipping', label: '削波' }, { value: 'bandwidth', label: '带宽不足' },
          ] },
        ],
        buildInstr: (v): Record<string, string> =>
          v.enhance_mode === 'restore'
            ? { enhance_mode: v.enhance_mode, issue_type: v.issue_type }
            : { enhance_mode: v.enhance_mode },
      },
      {
        id: 'speech_separation',
        label: '说话人分离',
        textLabel: 'AuK说话人分离',
        uploadKey: 'speech_separation',
        widgets: [
          { kind: 'seg', key: 'speaker_order', label: '输出顺序', options: [
            { value: 'dialog_order', label: '按对话顺序' }, { value: 'role', label: '按角色' },
          ] },
        ],
        buildInstr: (v) => ({ speaker_order: v.speaker_order }),
      },
      {
        id: 'music_separation',
        label: '人声歌声提取',
        textLabel: 'AuK人声提取',
        uploadKey: 'music_separation',
        widgets: [
          { kind: 'seg', key: 'extract_mode', label: '提取目标', options: [
            { value: 'vocal', label: '人声' }, { value: 'instrumental', label: '伴奏' },
          ] },
        ],
        buildInstr: (v) => ({ extract_mode: v.extract_mode }),
      },
      {
        id: 'target_speaker_extraction',
        label: '目标说话人提取',
        textLabel: 'AuK目标说话人提取',
        uploadKey: 'target_speaker_extraction',
        widgets: [
          { kind: 'text', key: 'speaker_content', label: '目标说话人说的内容', textarea: true, required: true },
        ],
        buildInstr: (v) => ({ speaker_content: v.speaker_content }),
        buildText: (v) => `AuK目标说话人提取:${v.speaker_content}`.slice(0, 50),
      },
    ],
  },
  {
    id: 'raw',
    label: '🛠️ 自定义',
    modes: [
      {
        id: 'raw',
        label: '自定义指令',
        textLabel: 'AuK自定义指令',
        uploadKey: 'raw',
        widgets: [
          { kind: 'text', key: 'raw_instruction', label: '完整指令', textarea: true, required: true },
          { kind: 'number', key: 'gen_seconds', label: '目标时长（秒）', defaultValue: '10' },
        ],
        buildInstr: (v) => ({ raw_instruction: v.raw_instruction }),
        buildText: (v) => v.raw_instruction.slice(0, 50),
      },
    ],
  },
]

const toast = useToastStore()
const currentGroup = ref('gen')
const currentMode = ref('zeroshot_tts')
const modeValues = reactive<Record<string, Record<string, string>>>({})
const uploads = reactive<Record<string, string | null>>({})

// 初始化所有模式的控件初值
for (const g of AUK_GROUPS) {
  for (const m of g.modes) {
    modeValues[m.id] = {}
    uploads[m.id] = null
    for (const w of m.widgets) {
      modeValues[m.id][w.key] = w.kind === 'number' ? (w as { defaultValue: string }).defaultValue : ''
    }
  }
}

const activeMode = computed<AukMode>(() => {
  const g = AUK_GROUPS.find((g) => g.id === currentGroup.value)!
  return g.modes.find((m) => m.id === currentMode.value) || g.modes[0]
})

function switchGroup(groupId: string) {
  currentGroup.value = groupId
  const g = AUK_GROUPS.find((g) => g.id === groupId)!
  currentMode.value = g.modes[0].id
}

onMounted(() => {
  loadSpeakers()
})

// 任务栈：支持并行提交，每条结果独立跟踪
const { tasks, submitting, submitTask, dismiss } = useTaskStack()

async function submit() {
  const m = activeMode.value
  const v = modeValues[m.id] || {}

  // 校验
  for (const w of m.widgets) {
    if (w.kind === 'text' && (w as { required?: boolean }).required && !v[w.key]?.trim()) {
      toast.show(`请填写「${(w as { label: string }).label}」`, true)
      return
    }
    if (w.kind === 'speakers' && (w as { required?: boolean }).required && !v[w.key]?.trim()) {
      // zeroshot_tts 允许说话人与参考音频二选一
      if (!(m.id === 'zeroshot_tts' && uploads[m.id])) {
        toast.show(`请选择「${(w as { label: string }).label}」`, true)
        return
      }
    }
  }
  if (m.uploadKey && !uploads[m.id]) {
    toast.show('请上传音频', true)
    return
  }

  const instr = m.buildInstr ? m.buildInstr(v) : {}
  if (Object.keys(instr).length === 0 && m.widgets.length > 0) {
    // 无自定义 buildInstr 时按控件平铺
    for (const w of m.widgets) {
      if (w.kind === 'seg' || w.kind === 'number') instr[w.key] = v[w.key]
    }
  }

  const fd = new FormData()
  fd.append('model', 'auk')
  fd.append('mode', m.id)
  fd.append('text', m.buildText ? m.buildText(v) : m.textLabel)
  fd.append('instruction_params', JSON.stringify(instr))
  if (m.uploadKey && uploads[m.id]) fd.append(m.id === 'zeroshot_tts' ? 'ref_audio' : 'source_audio', uploads[m.id]!)
  // zeroshot_tts 说话人二选一
  if (m.id === 'zeroshot_tts' && v.speaker_id) fd.append('speaker_id', v.speaker_id)
  // raw 模式的 gen_seconds
  if (m.id === 'raw') fd.append('gen_seconds', v.gen_seconds)

  await submitTask(fd, {
    doneToast: '音频处理完成！',
    processingText: '🔧 正在处理，请稍候...',
  })
}
</script>

<template>
  <AppShell>
    <div class="auk-page">
      <header class="page-header">
        <h1>🎛️ AuK 音频工具箱</h1>
        <p>19 种音频编辑与生成模式，按分组选择</p>
      </header>

      <div class="group-tabs">
        <button
          v-for="g in AUK_GROUPS"
          :key="g.id"
          class="group-tab"
          :class="{ active: g.id === currentGroup }"
          @click="switchGroup(g.id)"
        >
          {{ g.label }}
        </button>
      </div>

      <div v-if="AUK_GROUPS.find((g) => g.id === currentGroup)!.modes.length > 1" class="mode-tabs">
        <button
          v-for="m in AUK_GROUPS.find((g) => g.id === currentGroup)!.modes"
          :key="m.id"
          class="mode-tab"
          :class="{ active: m.id === currentMode }"
          @click="currentMode = m.id"
        >
          {{ m.label }}
        </button>
      </div>

      <section class="form-card">
        <template v-for="w in activeMode.widgets" :key="w.key">
          <AudioUpload
            v-if="w.kind === 'upload'"
            v-model="uploads[activeMode.id]"
            :label="w.label"
            endpoint="/tts/auk/upload-audio"
            :help="w.help"
          />

          <div v-else-if="w.kind === 'text'" class="field" :class="{ full: w.textarea }">
            <label :for="`w-${w.key}`">{{ w.label }}</label>
            <textarea v-if="w.textarea" :id="`w-${w.key}`" v-model="modeValues[activeMode.id][w.key]" rows="3" :placeholder="w.placeholder" />
            <input v-else :id="`w-${w.key}`" v-model="modeValues[activeMode.id][w.key]" type="text" :placeholder="w.placeholder" />
          </div>

          <div v-else-if="w.kind === 'speakers'" class="field">
            <label :for="`w-${w.key}`">{{ w.label }}</label>
            <select :id="`w-${w.key}`" v-model="modeValues[activeMode.id][w.key]">
              <option value="">-- 请选择说话人 --</option>
              <option v-for="s in speakers" :key="s.id" :value="s.id">{{ s.name }}</option>
            </select>
          </div>

          <div v-else-if="w.kind === 'seg'" class="field full">
            <label>{{ w.label }}</label>
            <div class="seg-group">
              <button
                v-for="opt in w.options"
                :key="opt.value"
                class="seg-btn"
                :class="{ active: modeValues[activeMode.id][w.key] === opt.value }"
                @click="modeValues[activeMode.id][w.key] = opt.value"
              >
                {{ opt.label }}
              </button>
            </div>
          </div>

          <div v-else-if="w.kind === 'number'" class="field">
            <label :for="`w-${w.key}`">{{ w.label }}</label>
            <input :id="`w-${w.key}`" v-model="modeValues[activeMode.id][w.key]" type="number" step="any" />
          </div>
        </template>

        <p v-if="!activeMode.widgets.length && activeMode.uploadKey" class="help">
          此模式只需上传音频，无需额外参数
        </p>

        <button class="btn-generate" :disabled="submitting" @click="submit">
          {{ submitting ? '提交中...' : '🎛️ 提交处理' }}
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
  margin-bottom: 16px;
}

.group-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.group-tab {
  padding: 9px 16px;
  border: 1px solid var(--border-mid);
  border-radius: 22px;
  background: var(--bg-2);
  color: var(--text-2);
  font-size: 0.9rem;
  cursor: pointer;
  transition: all 0.2s;
}

.group-tab.active {
  background: linear-gradient(135deg, #f59e0b 0%, #f97316 100%);
  border-color: transparent;
  color: #fff;
  font-weight: 700;
}

.mode-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 16px;
}

.mode-tab {
  padding: 7px 14px;
  border: 1px solid var(--border-mid);
  border-radius: 18px;
  background: var(--bg-2);
  color: var(--text-2);
  font-size: 0.86rem;
  cursor: pointer;
}

.mode-tab.active {
  background: var(--neon-1);
  border-color: transparent;
  color: white;
  font-weight: 600;
}

.form-card {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 24px;
  background: var(--bg-2);
  border-radius: 14px;
  box-shadow: var(--shadow-card);
}

.field label {
  display: block;
  font-size: 0.9rem;
  font-weight: 600;
  color: var(--text-1);
  margin-bottom: 6px;
}

.field.full {
  grid-column: 1 / -1;
}

textarea,
input,
select {
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  font-size: 0.95rem;
  font-family: inherit;
  background: var(--bg-3);
}

.seg-group {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.seg-btn {
  padding: 7px 14px;
  border: 1px solid var(--border-mid);
  border-radius: 16px;
  background: var(--bg-2);
  color: var(--text-2);
  font-size: 0.85rem;
  cursor: pointer;
}

.seg-btn.active {
  background: rgba(251, 191, 36, 0.1);
  border-color: #ffcc80;
  color: var(--warn);
  font-weight: 600;
}

.help {
  font-size: 0.82rem;
  color: var(--text-3);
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
}

.btn-generate:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
</style>
