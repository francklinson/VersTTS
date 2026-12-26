#!/usr/bin/env python3
"""
任务事件 SSE 路由 —— 后端实时通知通道

GET /tasks/events 返回 text/event-stream，前端用 EventSource 订阅，
替代定时轮询 /tasks/list。任务状态变更时由 backend.event_bus 广播推送。

事件格式（SSE data 为 JSON）：
  event: task_update
  data: {"event":"submitted|processing|progress|completed|failed|cancelled",
         "task_id":"...", "data":{...}}
"""

import asyncio
import json
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from backend.logger_config import system_logger
from backend.event_bus import task_event_bus

router = APIRouter(tags=["任务事件"])


@router.get("/events")
async def task_events(request: Request):
    """SSE 端点：推送任务状态变更事件到前端。

    客户端用 `new EventSource('/api/tasks/events')` 订阅。
    连接保持期间，任务队列的每次状态变更都会实时推送；
    客户端断开时自动取消订阅。
    """

    queue = task_event_bus.subscribe()

    async def event_generator():
        try:
            # 先发一个 hello 事件，让前端确认连接建立
            yield "event: hello\ndata: {}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    # 带超时地等待，便于周期性检测客户端断开
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    payload = json.dumps(event, ensure_ascii=False)
                    yield f"event: task_update\ndata: {payload}\n\n"
                except asyncio.TimeoutError:
                    # 无事件期间发送心跳，保持连接（防代理超时断开）
                    yield ": heartbeat\n\n"
        except asyncio.CancelledError:
            pass
        except Exception as e:
            system_logger.error(f"【SSE】事件流异常: {e}")
        finally:
            task_event_bus.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Nginx 不缓冲，确保实时推送
        },
    )
