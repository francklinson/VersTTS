/**
 * 测试全局 setup：
 * - 安装 Pinia（每个用例独立的 setActivePinia）
 * - localStorage mock（jsdom 有实现，但确保用例间状态清干净）
 * - fetch / EventSource mock（useTask 与 api 层测试用）
 */
import { createPinia, setActivePinia } from 'pinia'
import { vi, beforeEach } from 'vitest'

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
})

/** 构造可断言的 fetch Response */
export function jsonResponse(body: unknown, init: ResponseInit = {}) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
    ...init,
  })
}

/** EventSource mock：只实现 useTask 用到的 API */
export class MockEventSource {
  static instances: MockEventSource[] = []
  url: string
  onerror: (() => void) | null = null
  private listeners = new Map<string, ((e: { data: string }) => void)[]>()

  constructor(url: string) {
    this.url = url
    MockEventSource.instances.push(this)
  }

  addEventListener(type: string, cb: (e: { data: string }) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) || []), cb])
  }

  /** 测试侧触发一个 task_update 事件 */
  emitTaskUpdate(evt: { task_id: string; event: string; data?: unknown }) {
    for (const cb of this.listeners.get('task_update') || []) {
      cb({ data: JSON.stringify(evt) })
    }
  }

  close() {
    MockEventSource.instances = MockEventSource.instances.filter((i) => i !== this)
  }

  static get last(): MockEventSource | undefined {
    return MockEventSource.instances[MockEventSource.instances.length - 1]
  }
}

vi.stubGlobal('EventSource', MockEventSource)

// jsdom 没有 matchMedia（theme store / AmbientBackground 依赖）
vi.stubGlobal(
  'matchMedia',
  vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }))
)
