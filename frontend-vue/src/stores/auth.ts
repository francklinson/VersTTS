import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { apiJson } from '@/api/client'

interface UserInfo {
  username: string
  is_admin?: boolean
  [key: string]: unknown
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref<string | null>(localStorage.getItem('versTTS_token'))
  const user = ref<UserInfo | null>(null)
  const isAdmin = computed(() => !!user.value?.is_admin)

  function setToken(t: string) {
    token.value = t
    localStorage.setItem('versTTS_token', t)
  }

  function logout() {
    token.value = null
    user.value = null
    localStorage.removeItem('versTTS_token')
    // 兼容清理旧登录标记
    localStorage.removeItem('versTTS_auth')
    localStorage.removeItem('versTTS_username')
  }

  /** 异步拉取 /auth/me 缓存用户信息（含 is_admin），不阻塞渲染 */
  async function fetchMe() {
    if (!token.value || user.value) return
    try {
      user.value = await apiJson<UserInfo>('/auth/me')
    } catch (e) {
      // 401 已由 apiFetch 处理；其它错误忽略但留控制台痕迹
      console.warn('[auth] 拉取用户信息失败:', e instanceof Error ? e.message : e)
    }
  }

  return { token, user, isAdmin, setToken, logout, fetchMe }
})
