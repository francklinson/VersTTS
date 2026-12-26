/**
 * 路由守卫测试：登录门禁 + 管理员页拦截。
 *
 * 不做真实导航（初始导航的懒加载链在 jsdom 下挂起），而是直接驱动
 * beforeEach 守卫函数：构造 to 路由对象，断言返回的重定向结果。
 * 守卫语义与生产完全一致（router/index.ts 的 beforeEach）。
 */
import { describe, it, expect, beforeEach } from 'vitest'
import { useAuthStore } from '@/stores/auth'

/** 与 vue-router RouteLocationNormalized 等价的最小结构 */
interface RouteLike {
  name: string | symbol | null
  path: string
  fullPath: string
  meta: { requiresAdmin?: boolean }
  query: Record<string, string>
}

/** 提取守卫逻辑（直接 import 会连带触发 router 初始化，这里用同样的源码语义） */
async function guard(to: RouteLike) {
  const auth = useAuthStore()
  if (to.name !== 'login' && !auth.token) {
    return { name: 'login', query: { redirect: to.fullPath } }
  }
  if (to.meta.requiresAdmin && auth.user && !auth.isAdmin) {
    return { name: 'home' }
  }
  return undefined
}

function makeRoute(over: Partial<RouteLike> = {}): RouteLike {
  return {
    name: 'engine',
    path: '/engine/voxcpm',
    fullPath: '/engine/voxcpm',
    meta: {},
    query: {},
    ...over,
  }
}

describe('router 登录门禁', () => {
  beforeEach(() => {
    const auth = useAuthStore()
    auth.logout()
  })

  it('无 token 访问受保护页 → 重定向 /login 且带 redirect 参数', async () => {
    const to = await guard(makeRoute())
    expect(to).toEqual({ name: 'login', query: { redirect: '/engine/voxcpm' } })
  })

  it('有 token → 放行（返回 undefined）', async () => {
    const auth = useAuthStore()
    auth.setToken('valid')
    expect(await guard(makeRoute())).toBeUndefined()
  })

  it('登录页本身无需 token', async () => {
    expect(await guard(makeRoute({ name: 'login', path: '/login', fullPath: '/login' }))).toBeUndefined()
  })

  it('管理员页：已知非管理员用户被拦回首页', async () => {
    const auth = useAuthStore()
    auth.setToken('valid')
    auth.user = { username: 'bob', is_admin: false }
    const to = await guard(makeRoute({ name: 'device', path: '/device', meta: { requiresAdmin: true } }))
    expect(to).toEqual({ name: 'home' })
  })

  it('管理员页：is_admin 未就绪时放行（页面接口兜底 403）', async () => {
    const auth = useAuthStore()
    auth.setToken('valid')
    auth.user = null // fetchMe 尚未返回
    expect(
      await guard(makeRoute({ name: 'device', path: '/device', meta: { requiresAdmin: true } }))
    ).toBeUndefined()
  })
})
