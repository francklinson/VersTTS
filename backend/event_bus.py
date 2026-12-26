#!/usr/bin/env python3
"""
任务事件总线 —— SSE 后端通知通道

任务队列在各状态变更点调用 event_bus.publish()，SSE 端点 (/tasks/events)
订阅该总线，将事件实时推送到前端，替代前端定时轮询。

设计：
- 每个连接的 SSE 客户端持有一个 asyncio.Queue，总线遍历所有队列非阻塞投递。
- publish 可在任意线程/协程调用：若在事件循环线程内直接 put_nowait，
  跨线程则用 run_coroutine_threadsafe 调度到主循环（与 progress_updater 同思路）。
- 客户端队列满（积压超过 maxsize）时丢弃该事件并记日志，避免慢客户端拖垮总线。
"""

import asyncio
from typing import Any, Dict, Optional

from backend.logger_config import system_logger


class TaskEventBus:
    """任务事件总线（多生产者、多订阅者广播）"""

    def __init__(self):
        self._subscribers: Dict[int, asyncio.Queue] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._next_sub_id = 0

    def set_loop(self, loop: asyncio.AbstractEventLoop):
        """设置事件循环（在队列 worker 启动时调用）"""
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        """订阅事件，返回一个专属队列。SSE 端点持有它读取事件。"""
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        sub_id = self._next_sub_id
        self._next_sub_id += 1
        self._subscribers[sub_id] = queue
        system_logger.info(f"【事件总线】新订阅者 sub_id={sub_id}，当前订阅数={len(self._subscribers)}")
        return queue

    def unsubscribe(self, queue: asyncio.Queue):
        """取消订阅（SSE 连接断开时调用）"""
        for sub_id, q in list(self._subscribers.items()):
            if q is queue:
                del self._subscribers[sub_id]
                system_logger.info(f"【事件总线】订阅者离开 sub_id={sub_id}，当前订阅数={len(self._subscribers)}")
                break

    def publish(self, event: Dict[str, Any]):
        """广播事件给所有订阅者。可在任意线程调用。

        event 结构：{"event": "submitted|processing|progress|completed|failed|cancelled",
                    "task_id": "...", "data": {...}}
        """
        if not self._subscribers:
            return
        if self._loop and self._loop.is_running():
            # 检查是否在事件循环线程内
            try:
                if asyncio.get_running_loop() is self._loop:
                    self._broadcast(event)
                    return
            except RuntimeError:
                # 无当前事件循环（跨线程调用）
                pass
            # 跨线程：调度到主循环
            self._loop.call_soon_threadsafe(self._broadcast, event)
        else:
            # 循环未就绪：忽略（启动早期事件无订阅者，无影响）
            pass

    def _broadcast(self, event: Dict[str, Any]):
        """在事件循环线程内非阻塞投递"""
        for sub_id, queue in list(self._subscribers.items()):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                system_logger.warning(f"【事件总线】订阅者 sub_id={sub_id} 队列已满，丢弃事件 {event.get('event')}")


# 全局单例
task_event_bus = TaskEventBus()
