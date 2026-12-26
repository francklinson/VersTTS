<script setup lang="ts">
/**
 * 说话人管理页：完整移植旧 speaker_modal.html + speaker.js + index.html 内联逻辑。
 * - 录音模式：朗读文本（/recording_scripts 三档长度随机）+ MediaRecorder 录音 + 预览
 * - 上传模式：拖拽/选择音频文件 + ASR 自动识别参考文本（/speakers/asr-upload）
 * - 名称查重（/speakers/check-name）+ 保存（upload → save 两步）
 * - 列表：参考文本查看/编辑（PATCH）、删除确认（DELETE）、试听（/speakers/{id}/audio）
 */
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import AppShell from '@/components/AppShell.vue'
import AudioPlayer from '@/components/AudioPlayer.vue'
import { apiFetch } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { useToastStore } from '@/stores/toast'
import { loadSpeakers, speakers as globalSpeakers, type Speaker } from '@/api/speakers'

const toast = useToastStore()

// ========== 类型 ==========
interface SpeakerInfo {
  id: string
  name: string
  created_at: string
  audio_path?: string
  has_reference_text: boolean
  reference_text?: string
}

interface Script {
  id: string
  text: string
  type: string
  source: string
  duration: string
}

// ========== 标签页 ==========
const activeTab = ref<'record' | 'upload'>('record')

/** 创建面板是否展开（收起后页面只剩音色库，宽松得多） */
const showCreate = ref(true)

// ========== 共享：名称 ==========
const speakerName = ref('')
const nameStatus = ref<'' | 'checking' | 'ok' | 'taken' | 'invalid'>('')
let nameCheckTimer: ReturnType<typeof setTimeout> | null = null

const canSave = computed(() => {
  if (nameStatus.value !== 'ok') return false
  if (activeTab.value === 'upload') return !!selectedFile.value
  return !!recordedBlob.value
})

function onNameInput() {
  if (nameCheckTimer) clearTimeout(nameCheckTimer)
  const name = speakerName.value.trim()
  if (!name) {
    nameStatus.value = ''
    return
  }
  if (name.length < 2 || name.length > 20) {
    nameStatus.value = 'invalid'
    return
  }
  nameStatus.value = 'checking'
  nameCheckTimer = setTimeout(async () => {
    try {
      const resp = await apiFetch('/speakers/check-name', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: `name=${encodeURIComponent(name)}`,
      })
      const data = await resp.json()
      nameStatus.value = data.exists ? 'taken' : 'ok'
    } catch (e) {
      nameStatus.value = '' // 查重失败不阻塞保存
      console.warn('[speakers] 说话人查重失败:', e instanceof Error ? e.message : e)
    }
  }, 400)
}

// ========== 录音模式 ==========
const scripts = ref<Script[]>([])
const scriptLength = ref<'short' | 'medium' | 'long'>('short')
const currentScript = ref<Script | null>(null)

async function loadScripts() {
  try {
    const resp = await apiFetch(`/recording_scripts?length=${scriptLength.value}`)
    const data = await resp.json()
    if (data.success) {
      scripts.value = data.scripts || []
      pickRandomScript()
    }
  } catch (e) {
    currentScript.value = null
    console.warn('[speakers] 加载录音稿失败:', e instanceof Error ? e.message : e)
  }
}

function pickRandomScript() {
  if (scripts.value.length > 0) {
    currentScript.value = scripts.value[Math.floor(Math.random() * scripts.value.length)]
  }
}

function onScriptLengthChange() {
  loadScripts()
}

const isRecording = ref(false)
const recordTime = ref(0)
let mediaRecorder: MediaRecorder | null = null
let recordChunks: Blob[] = []
let recordTimer: ReturnType<typeof setInterval> | null = null
let recordStartTime = 0

const recordedBlob = ref<Blob | null>(null)
const recordPreviewUrl = ref<string | null>(null)

async function toggleRecording() {
  if (isRecording.value) stopRecording()
  else await startRecording()
}

async function startRecording() {
  if (!navigator.mediaDevices?.getUserMedia) {
    toast.show('录音需要 HTTPS 安全连接（localhost 或 https 访问）', true)
    return
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true },
    })
    let mimeType = 'audio/webm'
    if (MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) mimeType = 'audio/webm;codecs=opus'
    else if (MediaRecorder.isTypeSupported('audio/webm')) mimeType = 'audio/webm'
    else if (MediaRecorder.isTypeSupported('audio/ogg;codecs=opus')) mimeType = 'audio/ogg;codecs=opus'

    recordChunks = []
    mediaRecorder = new MediaRecorder(stream, { mimeType })
    mediaRecorder.ondataavailable = (e) => {
      if (e.data.size > 0) recordChunks.push(e.data)
    }
    mediaRecorder.onstop = () => {
      recordedBlob.value = new Blob(recordChunks, { type: mimeType })
      recordPreviewUrl.value = URL.createObjectURL(recordedBlob.value)
      stream.getTracks().forEach((t) => t.stop())
    }
    mediaRecorder.start(100)
    isRecording.value = true
    recordStartTime = Date.now()
    recordTime.value = 0
    recordTimer = setInterval(() => {
      recordTime.value = Math.floor((Date.now() - recordStartTime) / 1000)
    }, 1000)
  } catch (err) {
    const e = err as DOMException
    let msg = '录音启动失败'
    if (e.name === 'NotAllowedError') msg = '请允许使用麦克风权限'
    else if (e.name === 'NotFoundError') msg = '未找到麦克风设备'
    else if (e.name === 'NotReadableError') msg = '麦克风被其他应用占用'
    toast.show(msg, true)
  }
}

function stopRecording() {
  if (mediaRecorder && isRecording.value) {
    mediaRecorder.stop()
    isRecording.value = false
    if (recordTimer) clearInterval(recordTimer)
    toast.show('录音完成，可预览后保存')
  }
}

function discardRecording() {
  if (recordPreviewUrl.value) URL.revokeObjectURL(recordPreviewUrl.value)
  recordedBlob.value = null
  recordPreviewUrl.value = null
  recordTime.value = 0
}

const recordTimeText = computed(() => {
  const m = Math.floor(recordTime.value / 60).toString().padStart(2, '0')
  const s = (recordTime.value % 60).toString().padStart(2, '0')
  return `${m}:${s}`
})

// ========== 上传模式 ==========
const selectedFile = ref<File | null>(null)
const dragOver = ref(false)
const asrLoading = ref(false)
const referenceText = ref('')

const ALLOWED_EXT = ['.mp3', '.wav', '.flac', '.ogg', '.m4a', '.webm']

function validateAndSetFile(file: File) {
  const ext = '.' + file.name.split('.').pop()?.toLowerCase()
  if (!ALLOWED_EXT.includes(ext)) {
    toast.show('不支持的音频格式，请上传 MP3、WAV、FLAC、OGG、M4A 或 WEBM', true)
    return
  }
  selectedFile.value = file
  toast.show(`已选择：${file.name}`)
  // 上传模式选完文件自动 ASR 识别参考文本
  triggerASR(file)
}

function onFileInput(e: Event) {
  const input = e.target as HTMLInputElement
  if (input.files?.[0]) validateAndSetFile(input.files[0])
}

function onDrop(e: DragEvent) {
  dragOver.value = false
  const file = e.dataTransfer?.files?.[0]
  if (file) validateAndSetFile(file)
}

function removeFile() {
  selectedFile.value = null
  referenceText.value = ''
}

async function triggerASR(file: File) {
  asrLoading.value = true
  referenceText.value = ''
  try {
    const fd = new FormData()
    fd.append('audio', file)
    const resp = await apiFetch('/speakers/asr-upload', { method: 'POST', body: fd, timeoutMs: Infinity })  // ASR 同步识别，长音频可超 120s
    const data = await resp.json()
    if (data.success && data.text) {
      referenceText.value = data.text
      toast.show('语音识别完成，请核对修改参考文本')
    } else {
      toast.show('语音识别结果为空，请手动输入参考文本', true)
    }
  } catch {
    toast.show('语音识别失败，请手动输入参考文本', true)
  } finally {
    asrLoading.value = false
  }
}

// ========== 保存 ==========
const saving = ref(false)
const saveProgress = ref(0)
const saveProgressText = ref('')

async function saveSpeaker() {
  if (!canSave.value || saving.value) return
  const name = speakerName.value.trim()
  const file =
    activeTab.value === 'upload'
      ? selectedFile.value
      : recordedBlob.value
        ? new File([recordedBlob.value], `recording_${Date.now()}.webm`, {
            type: recordedBlob.value.type || 'audio/webm',
          })
        : null
  if (!file) {
    toast.show('请先录音或选择音频文件', true)
    return
  }

  // 录音模式参考文本 = 朗读文本；上传模式 = 输入框内容（可为空 → 保存时后端兜底 ASR）
  const refText =
    activeTab.value === 'record'
      ? currentScript.value?.text || ''
      : referenceText.value.trim()

  saving.value = true
  saveProgress.value = 10
  saveProgressText.value = '正在上传音频...'
  try {
    const fd = new FormData()
    fd.append('audio', file)
    fd.append('speaker_name', name)
    if (refText) fd.append('reference_text', refText)

    const uploadResp = await apiFetch('/speakers/upload', { method: 'POST', body: fd })
    const uploadData = await uploadResp.json()
    if (!uploadData.success) throw new Error(uploadData.message || '上传音频失败')

    saveProgress.value = 65
    saveProgressText.value = '正在保存说话人信息...'

    const saveFd = new FormData()
    saveFd.append('name', name)
    saveFd.append('audio_path', uploadData.audio_path || '')
    if (refText) saveFd.append('reference_text', refText)

    const saveResp = await apiFetch('/speakers/save', { method: 'POST', body: saveFd })
    const saveData = await saveResp.json()
    if (!saveData.success) throw new Error(saveData.message || '保存说话人失败')

    saveProgress.value = 100
    saveProgressText.value = '保存成功！'
    toast.show('说话人保存成功！')
    resetForm()
    await refreshList()
  } catch (e) {
    toast.show('保存失败: ' + (e instanceof Error ? e.message : String(e)), true)
  } finally {
    saving.value = false
    setTimeout(() => {
      saveProgress.value = 0
      saveProgressText.value = ''
    }, 1500)
  }
}

function resetForm() {
  speakerName.value = ''
  nameStatus.value = ''
  removeFile()
  discardRecording()
  pickRandomScript()
}

// ========== 列表 ==========
const list = ref<SpeakerInfo[]>([])
const listLoading = ref(false)
const editingRefText = ref<Record<string, string>>({})
const showRefTextEditor = ref<Record<string, boolean>>({})
const deletingSpeaker = ref<SpeakerInfo | null>(null)

async function refreshList() {
  listLoading.value = true
  try {
    const resp = await apiFetch('/speakers')
    const data = await resp.json()
    if (data.success) {
      list.value = data.speakers || []
      // 同步全局说话人下拉缓存
      globalSpeakers.value = list.value as unknown as Speaker[]
      await loadSpeakers(true)
    }
  } catch {
    toast.show('加载说话人列表失败', true)
  } finally {
    listLoading.value = false
  }
}

/** 试听地址：`<audio>` 元素无法携带 Authorization 头，走 ?token= 查询参数鉴权
 * （后端 security.py 对以 /audio 结尾的路径放行 URL token） */
function audioUrl(s: SpeakerInfo): string {
  const token = useAuthStore().token
  return `/speakers/${s.id}/audio${token ? `?token=${encodeURIComponent(token)}` : ''}`
}

function startEditRefText(s: SpeakerInfo) {
  showRefTextEditor.value[s.id] = true
  editingRefText.value[s.id] = s.reference_text || ''
}

async function saveRefText(s: SpeakerInfo) {
  const text = (editingRefText.value[s.id] || '').trim()
  if (!text) {
    toast.show('参考文本不能为空', true)
    return
  }
  try {
    const fd = new FormData()
    fd.append('reference_text', text)
    const resp = await apiFetch(`/speakers/${s.id}`, { method: 'PATCH', body: fd })
    const data = await resp.json()
    if (data.success) {
      toast.show('参考文本已保存')
      showRefTextEditor.value[s.id] = false
      refreshList()
    } else {
      toast.show(data.detail || '保存失败', true)
    }
  } catch (e) {
    toast.show('保存失败: ' + (e instanceof Error ? e.message : String(e)), true)
  }
}

async function confirmDelete() {
  const s = deletingSpeaker.value
  if (!s) return
  try {
    const resp = await apiFetch(`/speakers/${s.id}`, { method: 'DELETE' })
    const data = await resp.json()
    if (data.success) {
      toast.show('说话人已删除')
      deletingSpeaker.value = null
      refreshList()
    } else {
      toast.show(data.message || '删除失败', true)
    }
  } catch (e) {
    toast.show('删除失败: ' + (e instanceof Error ? e.message : String(e)), true)
  }
}

function fmtDate(v: string): string {
  if (!v) return ''
  const d = new Date(v)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

onMounted(() => {
  loadScripts()
  refreshList()
})

onBeforeUnmount(() => {
  if (recordTimer) clearInterval(recordTimer)
  discardRecording()
})
</script>

<template>
  <AppShell>
    <div class="speakers-page fade-slide-up">
      <header class="page-header">
        <div class="header-row">
          <div>
            <h1>🎙️ <span class="gradient-text">说话人管理</span></h1>
            <p>录制或上传参考音频，创建克隆音色预设；文本越准，克隆越像</p>
          </div>
          <button
            class="btn-neon header-create-btn"
            @click="showCreate = !showCreate"
          >
            {{ showCreate ? '收起创建面板' : '＋ 新建说话人' }}
          </button>
        </div>
      </header>

      <!-- ============ 创建面板（可收起） ============ -->
      <section v-show="showCreate" class="glass-card create-panel fade-slide-up">
          <!-- 标签页 -->
          <div class="tab-row">
            <button
              class="tab-btn"
              :class="{ active: activeTab === 'record' }"
              @click="activeTab = 'record'"
            >
              🎙️ 朗读录音
            </button>
            <button
              class="tab-btn"
              :class="{ active: activeTab === 'upload' }"
              @click="activeTab = 'upload'"
            >
              📤 上传音频
            </button>
          </div>

          <div class="create-inner">
          <!-- ===== 左：录音/上传 ===== -->
          <div v-if="activeTab === 'record'" class="tab-panel">
            <div class="script-box">
              <div class="script-head">
                <span class="script-title">📖 朗读文本</span>
                <div class="script-actions">
                  <select v-model="scriptLength" class="length-select" @change="onScriptLengthChange">
                    <option value="short">短文本 (5-8秒)</option>
                    <option value="medium">中等 (10-15秒)</option>
                    <option value="long">长文本 (15-20秒)</option>
                  </select>
                  <button class="btn-ghost btn-sm" @click="pickRandomScript">🔄 换一段</button>
                </div>
              </div>
              <div class="script-text">{{ currentScript?.text || '正在加载朗读文本...' }}</div>
              <div v-if="currentScript" class="script-meta">
                <span class="type-badge">{{ currentScript.type }}</span>
                <span class="source">{{ currentScript.source }}</span>
                <span class="duration">≈ {{ currentScript.duration }}</span>
              </div>
            </div>

            <!-- 录音按钮 -->
            <div class="record-zone">
              <button
                class="record-btn"
                :class="{ recording: isRecording }"
                @click="toggleRecording"
              >
                {{ isRecording ? '⏹' : '🎤' }}
              </button>
              <div class="record-info">
                <template v-if="isRecording">
                  <span class="record-timer">{{ recordTimeText }}</span>
                  <span class="record-status">正在录音，点击停止</span>
                </template>
                <span v-else class="record-status">
                  {{ recordedBlob ? '录音完成' : '点击按钮开始录音' }}
                </span>
              </div>
              <!-- 录音脉冲波纹 -->
              <div v-if="isRecording" class="pulse-rings">
                <span v-for="i in 3" :key="i" class="ring" :style="{ animationDelay: `${i * 0.5}s` }"></span>
              </div>
            </div>

            <!-- 录音预览 -->
            <div v-if="recordPreviewUrl" class="record-preview">
              <div class="preview-head">🔊 录音预览</div>
              <AudioPlayer :src="recordPreviewUrl" />
              <div class="preview-actions">
                <button class="btn-ghost btn-sm" @click="discardRecording">🗑 丢弃重录</button>
              </div>
            </div>
          </div>

          <!-- ===== 上传模式 ===== -->
          <div v-else class="tab-panel">
            <div
              class="drop-zone"
              :class="{ over: dragOver, 'has-file': !!selectedFile }"
              @dragover.prevent="dragOver = true"
              @dragleave="dragOver = false"
              @drop.prevent="onDrop"
              @click="($refs.fileInput as HTMLInputElement).click()"
            >
              <input ref="fileInput" type="file" accept=".mp3,.wav,.flac,.ogg,.m4a,.webm" hidden @change="onFileInput" />
              <template v-if="!selectedFile">
                <div class="drop-icon">🎵</div>
                <p class="drop-title">拖拽音频文件到此处，或点击选择</p>
                <p class="drop-hint">支持 MP3 / WAV / FLAC / OGG / M4A / WEBM，建议 10 秒以上清晰人声</p>
              </template>
              <template v-else>
                <div class="drop-icon">✅</div>
                <p class="drop-title">{{ selectedFile.name }}</p>
                <p class="drop-hint">{{ (selectedFile.size / 1024 / 1024).toFixed(2) }} MB</p>
              </template>
            </div>
            <div v-if="selectedFile" class="file-actions">
              <button class="btn-ghost btn-sm" @click="removeFile">移除文件</button>
            </div>

            <div class="field">
              <label>参考文本（音频中朗读的文字）</label>
              <textarea
                v-model="referenceText"
                rows="3"
                :disabled="asrLoading"
                :placeholder="asrLoading ? '🤖 正在自动语音识别，请稍候...' : '选择文件后自动识别，也可手动输入'"
              ></textarea>
              <p v-if="asrLoading" class="asr-hint"><span class="spinner"></span> 语音识别中...</p>
            </div>
          </div>

          <!-- ===== 右：名称 + 保存 ===== -->
          <div class="save-col">
            <div class="field">
              <label>说话人名称</label>
              <input
                v-model="speakerName"
                type="text"
                maxlength="20"
                placeholder="2-20 个字符"
                :class="{
                  invalid: nameStatus === 'invalid' || nameStatus === 'taken',
                  valid: nameStatus === 'ok',
                }"
                @input="onNameInput"
              />
              <p v-if="nameStatus === 'checking'" class="name-status checking">⏳ 检查中...</p>
              <p v-else-if="nameStatus === 'ok'" class="name-status ok">✓ 名称可用</p>
              <p v-else-if="nameStatus === 'taken'" class="name-status taken">✗ 该名称已被使用</p>
              <p v-else-if="nameStatus === 'invalid'" class="name-status taken">名称长度应在 2-20 个字符之间</p>
            </div>

            <button class="btn-neon save-btn" :disabled="!canSave || saving" @click="saveSpeaker">
              <span v-if="saving" class="spinner"></span>
              {{ saving ? '处理中...' : '💾 保存说话人' }}
            </button>

            <!-- 保存进度条 -->
            <div v-if="saveProgress > 0" class="progress-track">
              <div class="progress-bar" :style="{ width: saveProgress + '%' }"></div>
            </div>
            <p v-if="saveProgressText" class="progress-text">{{ saveProgressText }}</p>
          </div>
          </div><!-- /create-inner -->
      </section>

      <!-- ============ 音色库（全宽） ============ -->
      <section class="glass-card list-panel fade-slide-up">
          <div class="list-head">
            <h3>已保存音色 <span class="count-badge">{{ list.length }}</span></h3>
            <button class="btn-ghost btn-sm" @click="refreshList" :disabled="listLoading">
              {{ listLoading ? '刷新中...' : '🔄 刷新' }}
            </button>
          </div>

          <div v-if="listLoading && !list.length" class="empty">
            <span class="spinner"></span> 加载中...
          </div>
          <div v-else-if="!list.length" class="empty">
            <div class="empty-icon">📭</div>
            <p>暂无已保存的说话人</p>
            <p class="empty-hint">先在上方录制或上传一段参考音频</p>
          </div>

          <div v-else class="speaker-list">
            <div v-for="s in list" :key="s.id" class="speaker-item">
              <div class="sp-row">
              <div class="sp-avatar">{{ s.name.charAt(0) }}</div>
              <div class="sp-main">
                <div class="sp-name-row">
                  <span class="sp-name">{{ s.name }}</span>
                  <span class="ref-badge" :class="s.has_reference_text ? 'has' : 'missing'">
                    {{ s.has_reference_text ? '✓ 有参考文本' : '⚠ 缺少参考文本' }}
                  </span>
                </div>
                <div class="sp-meta">创建于 {{ fmtDate(s.created_at) }}</div>

                <!-- 参考文本展示/编辑 -->
                <div v-if="!showRefTextEditor[s.id]" class="ref-text-row">
                  <span v-if="s.has_reference_text" class="ref-text">{{ s.reference_text }}</span>
                  <a
                    v-if="s.has_reference_text"
                    class="ref-edit-link"
                    @click="startEditRefText(s)"
                  >编辑参考文本</a>
                  <template v-else>
                    <input
                      class="ref-input"
                      placeholder="请输入参考音频对应的文本内容..."
                      @keyup.enter="($event) => { editingRefText[s.id] = ($event.target as HTMLInputElement).value; saveRefText(s) }"
                    />
                    <button
                      class="btn-ghost btn-xs"
                      @click="editingRefText[s.id] = ($event as any); saveRefText(s)"
                    >保存</button>
                  </template>
                </div>
                <div v-else class="ref-text-row editing">
                  <input class="ref-input" v-model="editingRefText[s.id]" />
                  <button class="btn-ghost btn-xs" @click="saveRefText(s)">保存</button>
                  <button class="btn-ghost btn-xs" @click="showRefTextEditor[s.id] = false">取消</button>
                </div>
              </div>

              <div class="sp-actions">
                <button class="btn-danger btn-sm" @click="deletingSpeaker = s">🗑 删除</button>
              </div>
              </div><!-- /sp-row -->

              <!-- 播放器独占一行，不再挤压内容区 -->
              <div class="sp-audio-row">
                <AudioPlayer class="sp-audio" compact :src="audioUrl(s)" />
              </div>
            </div>
          </div>
        </section>

      <!-- ============ 删除确认弹窗 ============ -->
      <Teleport to="body">
        <div v-if="deletingSpeaker" class="modal-overlay" @click.self="deletingSpeaker = null">
          <div class="modal-box glass-card">
            <h3>确认删除</h3>
            <p>
              确定要删除说话人
              <strong style="color: var(--err)">{{ deletingSpeaker.name }}</strong> 吗？<br />
              <span class="modal-hint">此操作不可撤销</span>
            </p>
            <div class="modal-actions">
              <button class="btn-ghost" @click="deletingSpeaker = null">取消</button>
              <button class="btn-danger" @click="confirmDelete">🗑 删除</button>
            </div>
          </div>
        </div>
      </Teleport>
    </div>
  </AppShell>
</template>

<style scoped>
.page-header {
  margin-bottom: 18px;
}

.page-header h1 {
  font-size: 1.55rem;
  margin-bottom: 4px;
}

.page-header p {
  color: var(--text-2);
  font-size: 0.92rem;
}

/* 标题行：左侧标题 + 右侧"新建"按钮 */
.header-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.header-create-btn {
  padding: 10px 22px;
  font-size: 0.92rem;
  white-space: nowrap;
}

/* 创建面板改为两栏内部分工：录音/上传区 + 名称保存区 */
.create-panel {
  padding: 24px;
  margin-bottom: 20px;
}

.create-inner {
  display: grid;
  grid-template-columns: 3fr 2fr;
  gap: 24px;
  align-items: start;
}

.list-panel {
  padding: 24px;
}

/* 标签页 */
.tab-row {
  display: flex;
  gap: 6px;
  margin-bottom: 20px;
  background: var(--bg-3);
  border: 1px solid var(--border-dim);
  border-radius: 12px;
  padding: 4px;
}

.tab-btn {
  flex: 1;
  padding: 10px;
  border: none;
  border-radius: 9px;
  background: transparent;
  color: var(--text-2);
  font-size: 0.95rem;
  cursor: pointer;
  transition: all 0.2s;
}

.tab-btn.active {
  background: var(--accent-gradient);
  color: #fff;
  font-weight: 700;
  box-shadow: 0 3px 14px rgba(99, 102, 241, 0.35);
}

/* 朗读文本框 */
.script-box {
  padding: 16px;
  background: rgba(34, 211, 238, 0.05);
  border: 1px solid rgba(34, 211, 238, 0.2);
  border-radius: 12px;
  margin-bottom: 18px;
}

.script-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
  flex-wrap: wrap;
  gap: 8px;
}

.script-title {
  font-weight: 600;
  color: var(--info);
  font-size: 0.9rem;
}

.script-actions {
  display: flex;
  gap: 8px;
  align-items: center;
}

.length-select {
  width: auto;
  padding: 6px 10px;
  font-size: 0.82rem;
}

.script-text {
  padding: 14px;
  background: var(--bg-2);
  border-radius: 9px;
  font-size: 1rem;
  line-height: 1.8;
  color: var(--text-1);
  min-height: 64px;
}

.script-meta {
  margin-top: 8px;
  font-size: 0.8rem;
  color: var(--text-3);
  display: flex;
  gap: 10px;
  align-items: center;
}

.type-badge {
  padding: 2px 9px;
  background: rgba(34, 211, 238, 0.15);
  color: var(--info);
  border-radius: 5px;
}

/* 录音区 */
.record-zone {
  position: relative;
  display: flex;
  align-items: center;
  gap: 20px;
  padding: 22px 0;
}

.record-btn {
  width: 72px;
  height: 72px;
  border-radius: 50%;
  border: none;
  background: var(--accent-gradient);
  background-size: 200% 200%;
  font-size: 1.8rem;
  cursor: pointer;
  flex-shrink: 0;
  transition: all 0.25s;
  box-shadow: 0 4px 22px rgba(99, 102, 241, 0.45);
}

.record-btn:hover {
  transform: scale(1.06);
}

.record-btn.recording {
  background: linear-gradient(135deg, #ef4444 0%, #f97316 100%);
  animation: recPulse 1.2s ease-in-out infinite;
}

@keyframes recPulse {
  0%, 100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.5); }
  50% { box-shadow: 0 0 0 16px rgba(239, 68, 68, 0); }
}

.record-info {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.record-timer {
  font-size: 1.6rem;
  font-weight: 800;
  font-variant-numeric: tabular-nums;
  color: var(--err);
  text-shadow: 0 0 14px rgba(239, 68, 68, 0.5);
}

.record-status {
  color: var(--text-2);
  font-size: 0.9rem;
}

/* 波纹 */
.pulse-rings {
  position: absolute;
  left: 22px;
  top: 22px;
  pointer-events: none;
}
.ring {
  position: absolute;
  width: 72px;
  height: 72px;
  border: 2px solid rgba(239, 68, 68, 0.5);
  border-radius: 50%;
  animation: ringExpand 1.5s ease-out infinite;
}

@keyframes ringExpand {
  from { transform: scale(1); opacity: 0.8; }
  to { transform: scale(2.2); opacity: 0; }
}

/* 录音预览 */
.record-preview {
  margin-top: 8px;
  padding: 14px;
  background: var(--bg-3);
  border-radius: 10px;
  border: 1px solid var(--border-dim);
}

.preview-head {
  font-size: 0.85rem;
  color: var(--text-2);
  margin-bottom: 8px;
}

.record-preview audio,
.sp-audio {
  width: 100%;
}

.preview-actions {
  margin-top: 8px;
}

/* 上传区 */
.drop-zone {
  padding: 38px 20px;
  border: 2px dashed var(--border-mid);
  border-radius: 12px;
  text-align: center;
  cursor: pointer;
  transition: all 0.25s;
  margin-bottom: 14px;
}

.drop-zone:hover,
.drop-zone.over {
  border-color: var(--neon-1);
  background: rgba(99, 102, 241, 0.06);
  box-shadow: inset 0 0 30px rgba(99, 102, 241, 0.08);
}

.drop-zone.has-file {
  border-color: var(--ok);
  border-style: solid;
  background: rgba(52, 211, 153, 0.06);
}

.drop-icon {
  font-size: 2.4rem;
  margin-bottom: 10px;
}

.drop-title {
  font-size: 0.98rem;
  color: var(--text-1);
  margin-bottom: 6px;
}

.drop-hint {
  font-size: 0.82rem;
  color: var(--text-3);
}

.file-actions {
  margin-bottom: 14px;
}

/* 字段 */
.field {
  margin-bottom: 16px;
}

.field label {
  display: block;
  font-size: 0.9rem;
  font-weight: 600;
  color: var(--text-2);
  margin-bottom: 6px;
}

.field input.valid {
  border-color: var(--ok);
}

.field input.invalid {
  border-color: var(--err);
}

.name-status {
  margin-top: 5px;
  font-size: 0.8rem;
}
.name-status.ok { color: var(--ok); }
.name-status.taken { color: var(--err); }
.name-status.checking { color: var(--text-3); }

.asr-hint {
  margin-top: 6px;
  font-size: 0.82rem;
  color: var(--info);
  display: flex;
  align-items: center;
  gap: 6px;
}

/* 保存按钮 */
.save-btn {
  width: 100%;
}

.progress-track {
  margin-top: 14px;
  height: 6px;
  background: var(--bg-3);
  border-radius: 4px;
  overflow: hidden;
}

.progress-bar {
  height: 100%;
  background: var(--accent-gradient);
  border-radius: 4px;
  transition: width 0.4s ease;
  box-shadow: 0 0 10px rgba(99, 102, 241, 0.6);
}

.progress-text {
  margin-top: 6px;
  font-size: 0.8rem;
  color: var(--text-2);
}

/* 列表 */
.list-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 16px;
}

.list-head h3 {
  font-size: 1.05rem;
  display: flex;
  align-items: center;
  gap: 8px;
}

.count-badge {
  padding: 1px 9px;
  background: rgba(99, 102, 241, 0.2);
  color: var(--indigo-text);
  border-radius: 10px;
  font-size: 0.8rem;
}

.empty {
  text-align: center;
  color: var(--text-3);
  padding: 40px 0;
}

.empty-icon {
  font-size: 2.6rem;
  margin-bottom: 10px;
}

.empty-hint {
  font-size: 0.82rem;
  margin-top: 4px;
}

.speaker-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.speaker-item {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px 18px;
  background: var(--bg-3);
  border: 1px solid var(--border-dim);
  border-radius: 12px;
  transition: all 0.2s;
}

/* 上半行：头像 + 内容 + 删除 */
.sp-row {
  display: flex;
  gap: 14px;
}

/* 播放器独占底部整行 */
.sp-audio-row {
  padding-left: 54px; /* 对齐内容区（头像 40 + gap 14） */
}

.speaker-item:hover {
  border-color: rgba(99, 102, 241, 0.4);
  box-shadow: var(--glow-neon);
}

.sp-avatar {
  width: 44px;
  height: 44px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 12px;
  background: var(--accent-gradient);
  color: #fff;
  font-size: 1.2rem;
  font-weight: 800;
}

.sp-main {
  flex: 1;
  min-width: 0;
}

.sp-name-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.sp-name {
  font-weight: 700;
  font-size: 0.98rem;
}

.ref-badge {
  font-size: 0.72rem;
  padding: 2px 8px;
  border-radius: 9px;
}
.ref-badge.has {
  background: rgba(52, 211, 153, 0.12);
  color: var(--ok);
  border: 1px solid rgba(52, 211, 153, 0.3);
}
.ref-badge.missing {
  background: rgba(251, 191, 36, 0.1);
  color: var(--warn);
  border: 1px solid rgba(251, 191, 36, 0.3);
}

.sp-meta {
  font-size: 0.78rem;
  color: var(--text-3);
  margin-top: 3px;
}

.ref-text-row {
  margin-top: 7px;
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}

.ref-text {
  font-size: 0.8rem;
  color: var(--text-2);
  font-style: italic;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}

.ref-edit-link {
  font-size: 0.78rem;
  color: var(--neon-3);
  cursor: pointer;
}
.ref-edit-link:hover {
  text-decoration: underline;
}

.ref-input {
  flex: 1;
  min-width: 140px;
  padding: 6px 10px;
  font-size: 0.82rem;
}

.sp-actions {
  display: flex;
  align-items: flex-start;
  flex-shrink: 0;
}

.sp-audio {
  width: 100%;
  height: 36px;
}

.btn-sm {
  padding: 6px 12px;
  font-size: 0.82rem;
}
.btn-xs {
  padding: 4px 10px;
  font-size: 0.78rem;
}

/* 弹窗 */
.modal-overlay {
  position: fixed;
  inset: 0;
  z-index: 200;
  background: var(--modal-overlay);
  backdrop-filter: blur(6px);
  display: flex;
  align-items: center;
  justify-content: center;
}

.modal-box {
  width: min(420px, 90vw);
  padding: 26px;
  animation: fadeSlideUp 0.25s ease both;
}

.modal-box h3 {
  font-size: 1.1rem;
  margin-bottom: 12px;
}

.modal-box p {
  color: var(--text-2);
  line-height: 1.7;
  font-size: 0.95rem;
}

.modal-hint {
  font-size: 0.8rem !important;
  color: var(--text-3) !important;
}

.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  margin-top: 20px;
}

/* 保存列：名称输入 + 保存按钮纵向排列 */
.save-col {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.save-btn {
  width: 100%;
}

@media (max-width: 960px) {
  .create-inner {
    grid-template-columns: 1fr;
  }

  .sp-audio-row {
    padding-left: 0;
  }
}
</style>
