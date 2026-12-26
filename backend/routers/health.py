#!/usr/bin/env python3
"""
健康检查路由
"""

import psutil
from fastapi import APIRouter, Request

import torch
from backend.logger_config import OperationLogger, system_logger
from backend.config import models

router = APIRouter()


@router.get("/health")
async def health(request: Request):
    """健康检查

    注意：本端点在每个 TTS 页面初始化时都会被调用，且处于 async 事件循环中。
    - cpu_percent(interval=0.1) 会同步阻塞 100ms 采样 CPU，直接卡住事件循环，
      导致并发的 /speakers 等请求排队等待。改用 interval=None 取上次采样的
      即时值（非阻塞，首次返回 0.0 无妨，后续准确）。
    - torch.cuda.memory_allocated() 会触发 CUDA 同步；GPU 上有 TTS 任务运行时
      该调用要等当前 kernel 完成才返回，是"页面有时加载很久"的主因之一。
      改用 mem_get_info（无需同步当前流即可查询显存）并加短时缓存（1s），
      避免每次 health 都做一次 GPU 同步。
    """
    client_ip = request.client.host if request.client else "unknown"

    # 获取系统状态（非阻塞）
    cpu_percent = psutil.cpu_percent(interval=None)
    memory = psutil.virtual_memory()

    gpu_info = ""
    if torch.cuda.is_available():
        gpu_info = _get_gpu_mem_info_cached()

    OperationLogger.log_api_request("/health", "GET", {}, client_ip, 0)
    OperationLogger.log_system_status(cpu_percent, memory.percent, gpu_info)

    return {
        "status": "healthy",
        "cuda_available": torch.cuda.is_available(),
        "models_loaded": list(models.keys()),
        "system": {
            "cpu_percent": cpu_percent,
            "memory_percent": memory.percent,
            "gpu_memory": gpu_info
        }
    }


# GPU 显存信息短时缓存：避免每次 /health 都做一次 CUDA 同步。
# 健康检查只需粗略显存占用，1s 内复用上一次结果即可。
_gpu_mem_cache = {"value": "", "ts": 0.0}
_GPU_MEM_CACHE_TTL = 1.0  # 秒


def _get_gpu_mem_info_cached() -> str:
    import time as _time
    now = _time.monotonic()
    if now - _gpu_mem_cache["ts"] < _GPU_MEM_CACHE_TTL and _gpu_mem_cache["value"]:
        return _gpu_mem_cache["value"]
    try:
        # mem_get_info 返回 (free, total) 字节，无需同步当前计算流
        free, total = torch.cuda.mem_get_info()
        used = (total - free) / 1024 ** 3
        total_gb = total / 1024 ** 3
        info = f"{used:.2f}GB / {total_gb:.2f}GB"
    except Exception:
        # 兜底：回退到 memory_allocated（仅当前进程已分配，无需跨流同步）
        try:
            gpu_mem = torch.cuda.memory_allocated() / 1024 ** 3
            gpu_total = torch.cuda.get_device_properties(0).total_memory / 1024 ** 3
            info = f"{gpu_mem:.2f}GB / {gpu_total:.2f}GB"
        except Exception:
            info = ""
    _gpu_mem_cache["value"] = info
    _gpu_mem_cache["ts"] = now
    return info
