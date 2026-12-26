/**
 * Pinia stores 测试：auth（token 持久化）、theme（data-theme 同步）、toast（自动过期）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { nextTick } from 'vue'
import { useAuthStore } from '@/stores/auth'
import { useThemeStore } from '@/stores/theme'
import { useToastStore } from '@/stores/toast'
import { jsonResponse } from './setup'

describe('auth store', () => {
  it('setToken 持久化到 localStorage，logout 清空', () => {
    const auth = useAuthStore()
    auth.setToken('t1')
    expect(auth.token).toBe('t1')
    expect(localStorage.getItem('versTTS_token')).toBe('t1')

    auth.logout()
    expect(auth.token).toBeNull()
    expect(localStorage.getItem('versTTS_token')).toBeNull()
    // 兼容清理旧登录标记
    localStorage.setItem('versTTS_auth', '1')
    localStorage.setItem('versTTS_username', 'u')
    auth.logout()
    expect(localStorage.getItem('versTTS_auth')).toBeNull()
    expect(localStorage.getItem('versTTS_username')).toBeNull()
  })

  it('构造时从 localStorage 恢复 token', () => {
    localStorage.setItem('versTTS_token', 'restored')
    const auth = useAuthStore()
    expect(auth.token).toBe('restored')
  })

  it('fetchMe 拉取用户信息；无 token / 已有 user 时不发请求', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      jsonResponse({ success: true, username: 'alice', is_admin: true })
    ))

    const auth = useAuthStore()
    auth.setToken('t')
    await auth.fetchMe()
    expect(auth.user?.username).toBe('alice')
    expect(auth.isAdmin).toBe(true)

    // 已有 user 不重复拉
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockClear()
    await auth.fetchMe()
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('fetchMe 网络错误静默忽略', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('network down')))
    const auth = useAuthStore()
    auth.setToken('t')
    await expect(auth.fetchMe()).resolves.toBeUndefined()
    expect(auth.user).toBeNull()
  })
})

describe('theme store', () => {
  it('toggle 切换并同步 <html data-theme> 与 localStorage', async () => {
    const theme = useThemeStore()
    const before = theme.theme
    theme.toggle()
    expect(theme.theme).not.toBe(before)
    // watch 默认 pre flush，DOM 同步需等一拍
    await nextTick()
    expect(document.documentElement.dataset.theme).toBe(theme.theme)
    expect(localStorage.getItem('versTTS_theme')).toBe(theme.theme)
  })
})

describe('toast store', () => {
  beforeEach(() => vi.useFakeTimers())
  it('show 入列，5s 后自动移除', () => {
    vi.useRealTimers()
    const toast = useToastStore()
    toast.show('hello')
    toast.show('oops', true)
    expect(toast.toasts.length).toBe(2)
    expect(toast.toasts[1].isError).toBe(true)
  })

  it('5 秒后自动过期', () => {
    const toast = useToastStore()
    toast.show('will expire')
    vi.advanceTimersByTime(5100)
    expect(toast.toasts.length).toBe(0)
    vi.useRealTimers()
  })
})
