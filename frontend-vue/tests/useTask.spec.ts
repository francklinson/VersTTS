/**
 * useTask 订阅状态机测试：
 * SSE 优先 + 5s 兜底轮询 + 终态幂等，对应单条生成链路的核心正确性。
 *
 * useTask 的内部状态（subscribers/handledTerminals/EventSource）是模块级单例，
 * 为避免用例间串扰，每个用例通过 vi.resetModules() 重载模块取全新实例。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { useAuthStore } from '@/stores/auth'
import { MockEventSource, jsonResponse } from './setup'

type UseTaskModule = typeof import('@/composables/useTask')

describe('subscribeTask 状态机', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.resetModules()
    MockEventSource.instances = []
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  /** 重载 useTask 模块，拿到状态干净的实例 */
  async function freshUseTask(): Promise<UseTaskModule> {
    return await import('@/composables/useTask')
  }

  function makeCallbacks() {
    return {
      onCompleted: vi.fn(),
      onFailed: vi.fn(),
      onProcessing: vi.fn(),
      onQueued: vi.fn(),
      onError: vi.fn(),
    }
  }

  /** 订阅并等初始轮询完成（fetch 微任务链条 settle） */
  async function subscribeAndSettle(mod: UseTaskModule, taskId: string, cb: ReturnType<typeof makeCallbacks>) {
    mod.subscribeTask(taskId, cb)
    await vi.advanceTimersByTimeAsync(5000) // 初始轮询 + 一个完整周期都跑完
  }

  it('订阅即建全局唯一 EventSource，URL 带 JWT ?token=', async () => {
    const auth = useAuthStore()
    auth.setToken('test-token')
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ success: true, status: 'queued' })))

    const mod = await freshUseTask()
    mod.subscribeTask('t1', makeCallbacks())
    mod.subscribeTask('t2', makeCallbacks())

    expect(MockEventSource.instances.length).toBe(1)
    expect(MockEventSource.last?.url).toBe('/tasks/events?token=test-token')
  })

  it('订阅立即轮询一次，之后每 5s 兜底轮询', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ success: true, status: 'processing' }))
    vi.stubGlobal('fetch', fetchMock)

    const mod = await freshUseTask()
    const cb = makeCallbacks()
    await subscribeAndSettle(mod, 't1', cb)
    // 5s 窗口内：订阅即刻 1 次 + 周期触发 1 次
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(cb.onProcessing.mock.calls.length).toBeGreaterThanOrEqual(1)
  })

  it('轮询拉到 completed 触发回调并停止轮询', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({
      success: true, status: 'completed', audio_url: '/audio/a.wav',
    }))
    vi.stubGlobal('fetch', fetchMock)

    const mod = await freshUseTask()
    const cb = makeCallbacks()
    mod.subscribeTask('t1', cb)
    await vi.advanceTimersByTimeAsync(100)

    expect(cb.onCompleted).toHaveBeenCalledTimes(1)
    expect(cb.onCompleted).toHaveBeenCalledWith(expect.objectContaining({ status: 'completed' }))

    // 终态后不再轮询
    const callsAtTerminal = fetchMock.mock.calls.length
    await vi.advanceTimersByTimeAsync(15000)
    expect(fetchMock.mock.calls.length).toBe(callsAtTerminal)
  })

  it('SSE 与轮询双通道同任务终态只触发一次（幂等）', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ success: true, status: 'queued' }))
    vi.stubGlobal('fetch', fetchMock)

    const mod = await freshUseTask()
    const cb = makeCallbacks()
    mod.subscribeTask('t1', cb)
    await vi.advanceTimersByTimeAsync(100)

    // SSE 先到终态
    MockEventSource.last?.emitTaskUpdate({ task_id: 't1', event: 'completed', data: { status: 'completed' } })
    expect(cb.onCompleted).toHaveBeenCalledTimes(1)

    // 兜底轮询随后也返回 completed —— 不得重复触发
    fetchMock.mockResolvedValue(jsonResponse({ success: true, status: 'completed' }))
    await vi.advanceTimersByTimeAsync(15000)
    expect(cb.onCompleted).toHaveBeenCalledTimes(1)
  })

  it('SSE 推 failed/cancelled 走 onFailed；未订阅任务的事件被忽略', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ success: false })))

    const mod = await freshUseTask()
    const cb = makeCallbacks()
    mod.subscribeTask('t1', cb)
    await vi.advanceTimersByTimeAsync(100)

    MockEventSource.last?.emitTaskUpdate({ task_id: 't1', event: 'failed', data: { error_message: 'x' } })
    expect(cb.onFailed).toHaveBeenCalledTimes(1)

    MockEventSource.last?.emitTaskUpdate({ task_id: 't2', event: 'queued' })
    expect(cb.onQueued).toHaveBeenCalledTimes(0) // t2 未订阅
  })

  it('轮询 HTTP 非 200 触发 onError，但轮询继续', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ success: true, status: 'queued' }, { status: 500 }))
    vi.stubGlobal('fetch', fetchMock)

    const mod = await freshUseTask()
    const cb = makeCallbacks()
    await subscribeAndSettle(mod, 't1', cb)
    // 初始 1 次 + 周期 1 次，都非 200
    expect(cb.onError.mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(cb.onError).toHaveBeenCalledWith('HTTP 500')
  })

  it('success:false 的轮询响应被静默忽略', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ success: false, status: 'completed' })))

    const mod = await freshUseTask()
    const cb = makeCallbacks()
    await subscribeAndSettle(mod, 't1', cb)
    expect(cb.onCompleted).not.toHaveBeenCalled()
  })

  it('重复订阅同 taskId 覆盖旧回调', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ success: true, status: 'queued' })))
    const cb1 = makeCallbacks()
    const cb2 = makeCallbacks()

    const mod = await freshUseTask()
    mod.subscribeTask('t1', cb1)
    mod.subscribeTask('t1', cb2)
    await vi.advanceTimersByTimeAsync(100)

    MockEventSource.last?.emitTaskUpdate({ task_id: 't1', event: 'completed' })
    expect(cb1.onCompleted).not.toHaveBeenCalled()
    expect(cb2.onCompleted).toHaveBeenCalledTimes(1)
  })

  it('全部退订后关闭 EventSource', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ success: true, status: 'queued' })))

    const mod = await freshUseTask()
    mod.subscribeTask('t1', makeCallbacks())
    mod.subscribeTask('t2', makeCallbacks())
    expect(MockEventSource.instances.length).toBe(1)

    mod.unsubscribeTask('t1')
    expect(MockEventSource.instances.length).toBe(1) // 还有订阅者，保持连接
    mod.unsubscribeTask('t2')
    expect(MockEventSource.instances.length).toBe(0) // 全退订，关闭
  })
})
