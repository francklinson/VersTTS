<script setup lang="ts">
/**
 * 通用引擎表单：按 EngineField 配置渲染控件，v-model 同步表单值字典。
 * 支持 tagChips（点击插入标签到光标处）与 attrChips（属性分组芯片，追加/单选写入目标字段）。
 */
import { onMounted, reactive, nextTick, watch } from 'vue'
import type { EngineField } from '@/engines'
import { loadSpeakers, speakers } from '@/api/speakers'

const props = defineProps<{
  fields: EngineField[]
}>()

/** 表单值：字段名 -> 当前值。字段名直接对应 FormData 键 */
const model = defineModel<Record<string, string>>({ required: true })

function initValue(f: EngineField): string {
  if (f.defaultValue !== undefined) return String(f.defaultValue)
  return ''
}

// 确保每个字段有初值（渲染前补齐，避免控件闪空）
for (const f of props.fields) {
  if (model.value[f.name] === undefined) model.value[f.name] = initValue(f)
}

/** 为 fields 中所有缺失的键补默认值；EngineView 切模式复用同一实例，
 * 新模式的字段从未写过 → undefined，number/select/slider 控件显示默认但提交时被跳过，
 * 后端落到自己的默认值（与 UI 不一致）。切模式时必须补齐。 */
function initMissingDefaults(fields: EngineField[]) {
  for (const f of fields) {
    if (model.value[f.name] === undefined) model.value[f.name] = initValue(f)
    // speakersMulti 渲染为 name__1..n 的展开键
    if (f.type === 'speakersMulti') {
      const slots = f.slots || 2
      for (let i = 1; i <= slots; i++) {
        const key = `${f.name}__${i}`
        if (model.value[key] === undefined) model.value[key] = ''
      }
    }
  }
}

// 有 speakers 字段时懒加载说话人列表。
// 注意：EngineView 切模式复用同一实例只换 fields prop，必须 watch 而非仅 setup 时判断一次，
// 否则从无 speakers 的模式切到克隆模式时下拉会是空的。
if (props.fields.some((f) => f.type === 'speakers' || f.type === 'speakersMulti')) {
  onMounted(() => loadSpeakers())
}
watch(
  () => props.fields,
  (fields) => {
    // 切模式：新字段补默认值 + 清理芯片选中态（attrChips 状态按 field-name 索引，跨模式残留会误高亮）
    initMissingDefaults(fields)
    for (const k of Object.keys(chipSelected)) chipSelected[k] = false
    if (fields.some((f) => f.type === 'speakers' || f.type === 'speakersMulti')) loadSpeakers()
  },
)

/** 选中说话人的详情（含参考文字稿标记），供克隆引擎展示适配提示 */
function selectedSpeakerDetail(field: string) {
  const id = model.value[field]
  if (!id) return undefined
  return speakers.value.find((s) => s.id === id)
}

// 参考文本默认收起（一行提示），点击展开查看原文，避免整段文字稿突兀铺开
const refTextExpanded = reactive<Record<string, boolean>>({})

// ===== tagChips：点击插入标签到目标输入框光标处 =====
const targetRefs = reactive<Record<string, HTMLTextAreaElement | HTMLInputElement | undefined>>({})

function insertTag(field: EngineField, tag: string) {
  const target = field.target || 'text'
  const el = targetRefs[target]
  const current = model.value[target] || ''
  if (el) {
    // 光标处插入（对齐旧版 insertTag）
    const start = el.selectionStart ?? current.length
    const end = el.selectionEnd ?? current.length
    model.value[target] = current.substring(0, start) + tag + current.substring(end)
    nextTick(() => {
      el.focus()
      el.setSelectionRange(start + tag.length, start + tag.length)
    })
  } else {
    model.value[target] = current + tag
  }
}


// ===== attrChips =====
// 芯片选中状态：groupIndex-option 索引 → 是否选中
const chipSelected = reactive<Record<string, boolean>>({})

/** PilotTTS 情感芯片显示文本 → 提交 tag 的映射（提取自旧 pilottts.html emotions 数组） */
const EMOTION_TAG_MAP: Record<string, string> = {
  '😊 开心': 'happy',
  '😢 悲伤': 'sad',
  '😠 愤怒': 'angry',
  '😲 惊讶': 'surprise',
  '😨 恐惧': 'fear',
  '🤢 厌恶': 'disgust',
  '😐 严肃': 'serious',
  '🤔 关切': 'concern',
  '😔 忧郁': 'blue',
  '😏 轻蔑': 'disdain',
  '😶 中性': 'neutral',
  '🧠 心理': 'psychology',
}

function chipKey(field: EngineField, gi: number, oi: number) {
  return `${field.name}-${gi}-${oi}`
}

function attrChipClick(field: EngineField, gi: number, oi: number, option: string) {
  const key = chipKey(field, gi, oi)
  const target = field.target || ''
  const current = model.value[target] || ''

  if (field.chipMode === 'single') {
    // 单选模式：值直接写入目标字段（带映射则转换），再点取消
    if (chipSelected[key]) {
      chipSelected[key] = false
      model.value[target] = ''
    } else {
      // 清除同字段其他芯片
      for (const k of Object.keys(chipSelected)) {
        if (k.startsWith(`${field.name}-`)) chipSelected[k] = false
      }
      chipSelected[key] = true
      model.value[target] = EMOTION_TAG_MAP[option] ?? option
    }
  } else {
    // append 模式：同组互斥替换，逗号连接（对齐旧版 onToggleChip/addAttributeValue）
    const group = field.groups?.[gi]
    const wasSelected = chipSelected[key]
    let next = current
    if (wasSelected) {
      // 取消选中：从文本中移除
      if (next.includes(option + '，')) next = next.replace(option + '，', '')
      else if (next.includes('，' + option)) next = next.replace('，' + option, '')
      else next = next.replace(option, '')
      next = next.replace(/，+/g, '，').replace(/^，|，$/g, '').trim()
      chipSelected[key] = false
    } else {
      // 取消同组旧选中
      group?.options.forEach((_, i) => {
        const k = chipKey(field, gi, i)
        if (chipSelected[k]) {
          chipSelected[k] = false
          const old = group.options[i]
          if (next.includes(old + '，')) next = next.replace(old + '，', '')
          else if (next.includes('，' + old)) next = next.replace('，' + old, '')
          else next = next.replace(old, '')
        }
      })
      next = next.replace(/，+/g, '，').replace(/^，|，$/g, '').trim()
      next = next ? next + '，' + option : option
      chipSelected[key] = true
    }
    model.value[target] = next
  }
}
</script>

<template>
  <div class="engine-form">
    <div
      v-for="f in fields"
      :key="f.name"
      class="field"
      :class="{ full: f.type === 'textarea' || f.full }"
    >
      <label :for="`f-${f.name}`">{{ f.label }}</label>

      <template v-if="f.type === 'tagChips'">
        <div class="tag-grid">
          <button
            v-for="t in f.tags"
            :key="t.tag"
            type="button"
            class="tag-chip"
            @click="insertTag(f, t.tag)"
          >
            {{ t.label }}
          </button>
        </div>
      </template>

      <template v-else-if="f.type === 'attrChips'">
        <div v-for="(g, gi) in f.groups" :key="gi" class="attr-group">
          <span v-if="g.label" class="attr-group-title">{{ g.label }}</span>
          <div class="attr-grid">
            <button
              v-for="(opt, oi) in g.options"
              :key="opt"
              type="button"
              class="attr-chip"
              :class="{ selected: chipSelected[`${f.name}-${gi}-${oi}`] }"
              @click="attrChipClick(f, gi, oi, opt)"
            >
              {{ opt }}
            </button>
          </div>
        </div>
      </template>

      <textarea
        v-else-if="f.type === 'textarea'"
        :id="`f-${f.name}`"
        :ref="(el) => (targetRefs[f.name] = el as HTMLTextAreaElement)"
        v-model="model[f.name]"
        :placeholder="f.placeholder"
        rows="5"
      />

      <select v-else-if="f.type === 'select'" :id="`f-${f.name}`" v-model="model[f.name]">
        <option value="">-- 不指定 --</option>
        <option v-for="opt in f.options" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
      </select>

      <template v-else-if="f.type === 'speakers'">
        <select :id="`f-${f.name}`" v-model="model[f.name]">
          <option value="">-- 请选择说话人 --</option>
          <option v-for="s in speakers" :key="s.id" :value="s.id">
            {{ s.name }}{{ s.has_reference_text ? '' : '（缺参考文本）' }}
          </option>
        </select>
        <p v-if="model[f.name] && selectedSpeakerDetail(f.name)" class="speaker-detail" :class="{ warn: !selectedSpeakerDetail(f.name)?.has_reference_text }">
          <template v-if="selectedSpeakerDetail(f.name)?.has_reference_text">
            ✓ 已带参考文本
            <button
              v-if="selectedSpeakerDetail(f.name)?.reference_text"
              type="button"
              class="ref-toggle"
              @click="refTextExpanded[f.name] = !refTextExpanded[f.name]"
            >
              {{ refTextExpanded[f.name] ? '收起' : '查看' }}
            </button>
            <span v-if="refTextExpanded[f.name]" class="ref-text">{{ selectedSpeakerDetail(f.name)?.reference_text }}</span>
          </template>
          <template v-else>⚠ 该说话人缺少参考文字稿——Breeze 克隆需要音频的精确逐字稿，请先到「说话人管理」补录</template>
        </p>
      </template>

      <div v-else-if="f.type === 'speakersMulti'" class="speakers-multi" :id="`f-${f.name}`">
        <div v-for="i in f.slots || 2" :key="i" class="speakers-multi-slot">
          <label class="slot-label">{{ f.slotLabels?.[i - 1] || `说话人 ${i}` }}</label>
          <select v-model="model[`${f.name}__${i}`]">
            <option value="">-- 随机音色 --</option>
            <option v-for="s in speakers" :key="s.id" :value="s.id">{{ s.name }}</option>
          </select>
        </div>
      </div>

      <div v-else-if="f.type === 'slider'" class="slider-row">
        <input
          :id="`f-${f.name}`"
          v-model="model[f.name]"
          type="range"
          :min="f.min"
          :max="f.max"
          :step="f.step"
        />
        <span class="slider-value">{{ model[f.name] }}</span>
      </div>

      <input
        v-else-if="f.type === 'number'"
        :id="`f-${f.name}`"
        v-model="model[f.name]"
        type="number"
        :min="f.min"
        :max="f.max"
        :step="f.step"
      />

      <input
        v-else
        :id="`f-${f.name}`"
        :ref="(el) => (targetRefs[f.name] = el as HTMLInputElement)"
        v-model="model[f.name]"
        type="text"
        :placeholder="f.help || f.placeholder"
      />

      <p v-if="f.help" class="help">{{ f.help }}</p>
      <p v-if="f.required && !String(model[f.name] || '').trim()" class="required-hint">此项必填</p>
    </div>
  </div>
</template>

<style scoped>
.engine-form {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
}

.field.full {
  grid-column: 1 / -1;
}

label {
  display: block;
  font-size: 0.9rem;
  font-weight: 600;
  color: var(--text-2);
  margin-bottom: 6px;
}

/* 输入控件全局风格已在 main.css 定义，此处只处理组件内差异 */

/* speakersMulti：多说话人下拉（对话类引擎），一行一组下拉 */
.speakers-multi {
  display: flex;
  flex-direction: column;
  gap: 8px;

  .speakers-multi-slot {
    display: flex;
    align-items: center;
    gap: 8px;

    .slot-label {
      flex: 0 0 auto;
      min-width: 7.5em;
      font-size: 0.85rem;
      color: var(--text-2);
    }
  }
}

.speaker-detail {
  grid-column: 1 / -1;
  margin: 4px 0 0;
  font-size: 0.85rem;
  line-height: 1.5;
  color: var(--text-2);
  white-space: pre-wrap;
  word-break: break-all;
}
.speaker-detail.warn {
  color: var(--warn);
}
.ref-toggle {
  margin: 0 4px;
  padding: 0 6px;
  border: none;
  background: transparent;
  color: var(--neon-3);
  font-size: 0.82rem;
  cursor: pointer;
  text-decoration: underline;
  text-underline-offset: 2px;
}
.ref-toggle:hover {
  color: var(--neon-1);
}
.ref-text {
  display: block;
  margin-top: 4px;
  padding: 8px 10px;
  border-radius: 8px;
  background: rgba(var(--overlay-rgb), 0.05);
  border: 1px solid var(--border-dim);
}
.help {
  margin-top: 4px;
  font-size: 0.8rem;
  color: var(--text-3);
}

.required-hint {
  margin-top: 4px;
  font-size: 0.78rem;
  color: var(--warn);
}

.slider-row {
  display: flex;
  align-items: center;
  gap: 12px;
}

.slider-row input[type='range'] {
  flex: 1;
  accent-color: var(--neon-1);
}

.slider-value {
  min-width: 48px;
  text-align: right;
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--text-1);
  font-variant-numeric: tabular-nums;
}

/* ===== tagChips / attrChips ===== */
.tag-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.attr-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tag-chip {
  padding: 8px 16px;
  border: 1px solid var(--border-mid);
  border-radius: 9px;
  font-size: 0.85rem;
  color: var(--text-2);
  background: rgba(var(--overlay-rgb), 0.04);
  cursor: pointer;
  transition: all 0.18s ease;
  font-family: inherit;
}

.attr-chip {
  padding: 4px 12px;
  border: 1px solid var(--border-mid);
  border-radius: 8px;
  font-size: 0.8rem;
  color: var(--text-2);
  background: rgba(var(--overlay-rgb), 0.04);
  cursor: pointer;
  transition: all 0.18s ease;
  font-family: inherit;
}

.tag-chip:hover,
.attr-chip:hover {
  background: rgba(99, 102, 241, 0.15);
  border-color: rgba(99, 102, 241, 0.55);
  color: var(--text-1);
  transform: translateY(-1px);
  box-shadow: 0 3px 10px rgba(0, 0, 0, 0.25);
}

.tag-chip:active,
.attr-chip:active {
  transform: scale(0.95);
}

.attr-chip.selected {
  background: var(--accent-gradient);
  color: #fff;
  border-color: transparent;
  font-weight: 600;
  box-shadow: 0 0 14px rgba(99, 102, 241, 0.45);
}

.attr-group {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 8px;
}

.attr-group:last-child {
  margin-bottom: 0;
}

.attr-group-title {
  font-size: 0.78rem;
  color: var(--text-3);
  margin-right: 4px;
  font-weight: 600;
  white-space: nowrap;
}

@media (max-width: 640px) {
  .engine-form {
    grid-template-columns: 1fr;
  }
}
</style>
