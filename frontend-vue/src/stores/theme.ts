import { defineStore } from 'pinia'
import { ref, watch } from 'vue'

export type Theme = 'dark' | 'light'

const STORAGE_KEY = 'versTTS_theme'

function resolveInitial(): Theme {
  // index.html 的内联脚本已设置过 data-theme，这里对齐即可
  const attr = document.documentElement.dataset.theme
  if (attr === 'light' || attr === 'dark') return attr
  const saved = localStorage.getItem(STORAGE_KEY)
  if (saved === 'light' || saved === 'dark') return saved
  return window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'
}

export const useThemeStore = defineStore('theme', () => {
  const theme = ref<Theme>(resolveInitial())

  /** 应用到 <html data-theme> 并持久化 */
  function apply(t: Theme) {
    document.documentElement.dataset.theme = t
    localStorage.setItem(STORAGE_KEY, t)
  }

  function toggle() {
    theme.value = theme.value === 'dark' ? 'light' : 'dark'
  }

  // 初始同步一次（覆盖直接改 localStorage 后刷新等场景）
  apply(theme.value)
  watch(theme, apply)

  // 用户从未手动选择过时，跟随系统偏好变化
  const systemLight = window.matchMedia('(prefers-color-scheme: light)')
  const onSystemChange = (e: MediaQueryListEvent) => {
    if (!localStorage.getItem(STORAGE_KEY)) theme.value = e.matches ? 'light' : 'dark'
  }
  systemLight.addEventListener('change', onSystemChange)

  return { theme, toggle }
})
