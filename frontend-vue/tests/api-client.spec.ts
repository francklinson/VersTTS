/**
 * apiFetch / apiJson 鉴权封装测试：
 * Authorization 头合并、FormData 不设 Content-Type、401 踢回登录页。
 */
import { describe, it, expect, vi } from 'vitest'
import { apiFetch, apiJson, ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { jsonResponse } from './setup'

describe('apiFetch', () => {
  it('有 token 时自动带 Authorization 头', async () => {
    const auth = useAuthStore()
    auth.setToken('jwt-123')
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)

    await apiFetch('/speakers')
    const [, init] = fetchMock.mock.calls[0]
    expect(new Headers(init.headers).get('Authorization')).toBe('Bearer jwt-123')
  })

  it('无 token 不带 Authorization 头', async () => {
    const auth = useAuthStore()
    auth.logout()
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)

    await apiFetch('/speakers')
    const [, init] = fetchMock.mock.calls[0]
    expect(new Headers(init.headers).get('Authorization')).toBeNull()
  })

  it('JSON body 自动补 Content-Type；FormData 不设（浏览器带 boundary）', async () => {
    useAuthStore()
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)

    await apiFetch('/tasks/submit', { method: 'POST', body: JSON.stringify({ a: 1 }) })
    let headers = new Headers(fetchMock.mock.calls[0][1].headers)
    expect(headers.get('Content-Type')).toBe('application/json')

    const fd = new FormData()
    fd.append('text', 'hi')
    await apiFetch('/tasks/submit', { method: 'POST', body: fd })
    headers = new Headers(fetchMock.mock.calls[1][1].headers)
    expect(headers.get('Content-Type')).toBeNull()
  })

  it('调用方显式给的 Content-Type 不被覆盖', async () => {
    useAuthStore()
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)

    await apiFetch('/x', { headers: { 'Content-Type': 'text/plain' }, body: 'raw' })
    expect(new Headers(fetchMock.mock.calls[0][1].headers).get('Content-Type')).toBe('text/plain')
  })

  it('401 清 token、跳登录页并抛 ApiError', async () => {
    // jsdom 不实现导航：劫持 location.href setter 断言赋值
    const hrefSetter = vi.fn()
    Object.defineProperty(window, 'location', {
      writable: true,
      value: { ...window.location, set href(v: string) { hrefSetter(v) }, toString: () => 'http://localhost:3000/app/' },
    })

    const auth = useAuthStore()
    auth.setToken('expired')
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ detail: 'no auth' }, { status: 401 }))
    vi.stubGlobal('fetch', fetchMock)

    await expect(apiFetch('/speakers')).rejects.toThrow(ApiError)
    expect(auth.token).toBeNull()
    // redirect 回跳当前路由（测试环境初始路由为 /）
    expect(hrefSetter.mock.calls[0]?.[0]).toMatch(/^\/app\/login\?redirect=/)
  })
})

describe('apiJson', () => {
  it('非 2xx 抛 ApiError 并带出后端 detail', async () => {
    useAuthStore()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      jsonResponse({ detail: '引擎未就绪' }, { status: 503 })
    ))

    const err = await apiJson('/x').catch((e) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(503)
    expect(err.message).toBe('引擎未就绪')
  })

  it('非 2xx 且响应不是 JSON 时回退到通用错误信息', async () => {
    useAuthStore()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('bad gateway', { status: 502 })))

    const err = await apiJson('/x').catch((e) => e)
    expect(err.message).toBe('请求失败: 502')
  })
})
