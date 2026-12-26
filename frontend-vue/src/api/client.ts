/**
 * 统一带鉴权的 fetch 封装（对齐旧版 common.js 的 apiFetch）。
 * - 自动合并 Authorization 头；FormData 不设 Content-Type（浏览器带 boundary）
 * - 401：清 token 并踢回登录页
 * - 默认 120s 超时（AbortController）：生成/上传类请求由调用方显式放宽，
 *   避免浏览器默认「无限转圈然后莫名失败」
 */
import { useAuthStore } from '@/stores/auth'
import router from '@/router'

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

/** 默认请求超时（毫秒）。普通 CRUD 足够；TTS 生成类调用须传 timeoutMs 放宽。 */
const DEFAULT_TIMEOUT_MS = 120_000

export interface ApiFetchOptions extends RequestInit {
  /** 请求超时毫秒数；传 Infinity 关闭超时（配合任务队列轮询的长请求） */
  timeoutMs?: number
}

export async function apiFetch(path: string, opts: ApiFetchOptions = {}): Promise<Response> {
  const auth = useAuthStore()
  const headers = new Headers(opts.headers)
  if (auth.token) headers.set('Authorization', `Bearer ${auth.token}`)
  if (opts.body && !(opts.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }

  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS
  const controller = new AbortController()
  const timer = timeoutMs === Infinity ? null : setTimeout(() => controller.abort(), timeoutMs)
  let resp: Response
  try {
    resp = await fetch(path, { ...opts, headers, signal: controller.signal })
  } catch (e) {
    if (controller.signal.aborted) {
      throw new ApiError(0, `请求超时（${Math.round(timeoutMs / 1000)}s）: ${path}`)
    }
    throw e
  } finally {
    if (timer) clearTimeout(timer)
  }

  if (resp.status === 401) {
    auth.logout()
    window.location.href = `/app/login?redirect=${encodeURIComponent(router.currentRoute.value.fullPath)}`
    throw new ApiError(401, '未登录或登录已过期')
  }
  // 非 2xx 统一告警：调用方 catch 大多静默（下拉为空、列表为空），
  // 不打日志的话接口层故障（路由遮蔽、网关 502 等）在控制台毫无痕迹
  if (!resp.ok) {
    console.warn(`[API] ${opts.method || 'GET'} ${path} -> HTTP ${resp.status}`)
  }
  return resp
}

export async function apiJson<T>(path: string, opts: RequestInit = {}): Promise<T> {
  const resp = await apiFetch(path, opts)
  if (!resp.ok) {
    const detail = await resp.json().catch(() => null)
    throw new ApiError(resp.status, (detail as { detail?: string })?.detail || `请求失败: ${resp.status}`)
  }
  return resp.json() as Promise<T>
}
