/**
 * 说话人预设管理：/speakers 列表 + 当前选中项详情。
 * 克隆类引擎共用；说话人本身由旧前端 speaker_modal.html 管理，此处只读。
 */
import { ref } from 'vue'
import { apiJson } from '@/api/client'

export interface Speaker {
  id: string
  name: string
  description?: string
  /** 是否带参考文字稿（Breeze/需要精确 transcript 的克隆引擎硬依赖） */
  has_reference_text?: boolean
  /** 参考文字稿（截断到 100 字符，仅展示用） */
  reference_text?: string
  [key: string]: unknown
}

/** 全局说话人列表（响应式，供下拉框直接渲染） */
export const speakers = ref<Speaker[]>([])
let loaded = false

export async function loadSpeakers(force = false): Promise<Speaker[]> {
  if (loaded && !force) return speakers.value
  try {
    const data = await apiJson<{ success: boolean; speakers?: Speaker[] }>('/speakers')
    if (data.success && data.speakers) {
      speakers.value = data.speakers
      loaded = true
    }
  } catch (e) {
    // 未登录等场景静默失败，下拉显示空；但留控制台痕迹便于排查（此前接口
    // 被 404 遮蔽时这里无声吞错，表现为"下拉为空"毫无线索）
    console.warn('[speakers] 加载说话人列表失败:', e instanceof Error ? e.message : e)
  }
  return speakers.value
}
