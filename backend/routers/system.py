#!/usr/bin/env python3
"""
系统管理路由 - 显存监控和内存管理
"""

import gc
import os
import time
import asyncio
import torch
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from typing import Dict, List, Optional

from backend.logger_config import system_logger
from backend.config import models
from backend.core import (
    cleanup_memory,
    get_gpu_memory_info,
    log_gpu_memory_usage,
    clear_model_cache,
    get_gpu_hardware_info,
)
from backend.routers.auth import require_admin
from backend.task_queue import task_queue
from backend.routers.services import _service_registry

router = APIRouter()


class GPUMemoryResponse(BaseModel):
    """GPU内存信息响应"""
    allocated_gb: float
    reserved_gb: float
    total_gb: float
    free_gb: float
    device_name: Optional[str] = None
    cuda_available: bool


class ModelCacheResponse(BaseModel):
    """模型缓存信息响应"""
    loaded_models: List[str]
    count: int


class CleanupResponse(BaseModel):
    """清理操作响应"""
    success: bool
    message: str
    gpu_memory_before: Dict
    gpu_memory_after: Dict


@router.get("/gpu-memory", response_model=GPUMemoryResponse)
async def get_gpu_memory():
    """获取GPU内存使用情况"""
    mem_info = get_gpu_memory_info()

    device_name = None
    if torch.cuda.is_available():
        device_name = torch.cuda.get_device_name(0)

    return GPUMemoryResponse(
        allocated_gb=mem_info["allocated"],
        reserved_gb=mem_info["reserved"],
        total_gb=mem_info["total"],
        free_gb=mem_info["free"],
        device_name=device_name,
        cuda_available=torch.cuda.is_available()
    )


@router.get("/models", response_model=ModelCacheResponse)
async def get_loaded_models():
    """获取已加载的模型列表"""
    return ModelCacheResponse(
        loaded_models=list(models.keys()),
        count=len(models)
    )


@router.post("/cleanup", response_model=CleanupResponse)
async def cleanup_system_memory(_: Request = Depends(require_admin)):
    """
    清理系统内存和显存

    此操作会：
    1. 强制运行Python垃圾回收
    2. 清空PyTorch CUDA缓存
    3. 记录清理前后的显存使用情况
    """
    mem_before = get_gpu_memory_info()

    try:
        # 执行清理
        cleanup_memory(force_gc=True, empty_cache=True, synchronize=True)

        mem_after = get_gpu_memory_info()

        system_logger.info(
            f"【系统管理】内存清理完成 | "
            f"显存释放: {mem_before['allocated'] - mem_after['allocated']:.2f}GB"
        )

        return CleanupResponse(
            success=True,
            message="内存清理成功",
            gpu_memory_before=mem_before,
            gpu_memory_after=mem_after
        )

    except Exception as e:
        system_logger.error(f"【系统管理】内存清理失败: {e}")
        raise HTTPException(status_code=500, detail=f"内存清理失败: {str(e)}")


@router.post("/clear-model/{model_key}")
async def clear_specific_model(model_key: str, _: Request = Depends(require_admin)):
    """
    清理指定的模型缓存

    Args:
        model_key: 模型标识符，如 'chattts', 'f5tts', 'gpt_sovits_v2' 等
    """
    if model_key not in models:
        raise HTTPException(
            status_code=404,
            detail=f"模型不存在: {model_key}。已加载的模型: {list(models.keys())}"
        )

    mem_before = get_gpu_memory_info()

    try:
        clear_model_cache(model_key)

        mem_after = get_gpu_memory_info()
        released = mem_before["allocated"] - mem_after["allocated"]

        return {
            "success": True,
            "message": f"模型 {model_key} 已清理",
            "released_gb": released,
            "gpu_memory_before": mem_before,
            "gpu_memory_after": mem_after,
            "remaining_models": list(models.keys())
        }

    except Exception as e:
        system_logger.error(f"【系统管理】清理模型失败: {e}")
        raise HTTPException(status_code=500, detail=f"清理模型失败: {str(e)}")


@router.post("/clear-all-models")
async def clear_all_models(_: Request = Depends(require_admin)):
    """清理所有模型缓存"""
    # 运行守卫：有任务运行/排队时禁止清空，否则会打断正在合成中的任务，
    # 甚至 del 掉正在被推理使用的模型导致崩溃。
    qs = task_queue.get_queue_status()
    running = qs.get("processing_count", 0)
    pending = qs.get("pending_count", 0)
    if running > 0 or pending > 0:
        raise HTTPException(
            status_code=409,
            detail=f"当前有 {running} 个任务正在运行、{pending} 个排队中，请等待完成后再清空模型"
        )

    mem_before = get_gpu_memory_info()
    model_count = len(models)

    try:
        clear_model_cache(None)  # 清理所有模型

        mem_after = get_gpu_memory_info()
        released = mem_before["allocated"] - mem_after["allocated"]

        return {
            "success": True,
            "message": f"所有模型已清理，共 {model_count} 个",
            "released_gb": released,
            "gpu_memory_before": mem_before,
            "gpu_memory_after": mem_after
        }

    except Exception as e:
        system_logger.error(f"【系统管理】清理所有模型失败: {e}")
        raise HTTPException(status_code=500, detail=f"清理所有模型失败: {str(e)}")


@router.get("/status")
async def get_system_status():
    """获取系统状态概览"""
    mem_info = get_gpu_memory_info()

    return {
        "cuda_available": torch.cuda.is_available(),
        "device_name": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
        "gpu_memory": mem_info,
        "loaded_models": list(models.keys()),
        "model_count": len(models),
        "python_gc_count": len(gc.get_objects())
    }


@router.get("/gpu-occupancy")
async def get_gpu_occupancy(_: Request = Depends(require_admin)):
    """
    各 GPU 上本项目服务占用情况（供系统管理弹窗图表渲染）。

    聚合三路数据：
    1. nvidia-smi 逐卡硬件显存（系统级，含其他进程）
    2. 服务注册表逐服务 model_loaded / vram_used_mb（本项目占用）
    3. 任务队列 running / pending 计数（清空模型的运行守卫）
    """
    hw = get_gpu_hardware_info()
    now = time.time()
    # 心跳过期阈值：未加载模型的服务若超过此阈值未心跳，视为僵尸条目（已退出但未注销）。
    # 心跳间隔为 60s，阈值取 120s（2 倍间隔）留足余量，避免心跳刚好卡在边界导致服务时有时无。
    HEARTBEAT_STALE = 120.0

    # 按物理 GPU 分组本项目服务（过滤僵尸与未加载——未加载不占任何卡）
    gpu_services: Dict[str, list] = {}
    for sid, info in _service_registry.items():
        loaded = info.get("model_loaded", False)
        hb_age = now - info.get("last_heartbeat", now)
        if not loaded and hb_age > HEARTBEAT_STALE:
            continue  # 僵尸条目跳过
        gpu_id = info.get("gpu_id")
        if not loaded or gpu_id is None:
            continue  # 未加载（worker 未运行）不占用 GPU
        gpu_services.setdefault(gpu_id, []).append({
            "service_id": sid,
            "model_loaded": loaded,
            "current_version": info.get("current_version"),
            "vram_used_mb": info.get("vram_used_mb", 0),
            "last_used_time": info.get("last_used_time"),
        })

    gpus = []
    if hw.get("available"):
        for idx, g in enumerate(hw.get("gpus", [])):
            gid = str(idx)
            svcs = gpu_services.get(gid, [])
            project_vram_mb = sum(s["vram_used_mb"] for s in svcs)
            gpus.append({
                "gpu_id": gid,
                "name": g["name"],
                "total_gb": round(g["total_gb"], 2),
                "used_gb": round(g["used_gb"], 2),
                "free_gb": round(g["free_gb"], 2),
                "project_vram_gb": round(project_vram_mb / 1024, 2),
                "services": svcs,
            })

    # 未匹配到硬件的注册表分组（gpu_id 为 "unknown" 或越界）兜底展示
    for gid, svcs in gpu_services.items():
        if any(g["gpu_id"] == gid for g in gpus):
            continue
        project_vram_mb = sum(s["vram_used_mb"] for s in svcs)
        gpus.append({
            "gpu_id": gid,
            "name": "未知设备",
            "total_gb": 0.0,
            "used_gb": 0.0,
            "free_gb": 0.0,
            "project_vram_gb": round(project_vram_mb / 1024, 2),
            "services": svcs,
        })

    qs = task_queue.get_queue_status()
    running = qs.get("processing_count", 0)
    pending = qs.get("pending_count", 0)

    return {
        "gpus": gpus,
        "task_running": running,
        "task_pending": pending,
        "can_clear_models": running == 0 and pending == 0,
    }


# ========== 设备管理页总览 ==========

def _service_ram_mb_by_pattern() -> Dict[str, Dict]:
    """按命令行特征扫描本项目子服务进程的 RSS 内存与 PID。

    主服务/子服务都是独立 python 进程，启动命令含各自 *_service.py 文件名，
    以此归组；key 去掉 _service 后缀与注册表 service_id（如 "omnivoice"）对齐。
    找不到的返回空 dict。
    """
    import psutil
    groups: Dict[str, Dict] = {}
    try:
        me = psutil.Process().pid
        for proc in psutil.process_iter(["pid", "cmdline", "memory_info"]):
            try:
                if proc.info["pid"] == me or not proc.info["cmdline"]:
                    continue
                cmd = " ".join(proc.info["cmdline"])
                # 主服务（uvicorn 跑 backend.main）
                key = None
                if "backend.main" in cmd or "backend:app" in cmd:
                    key = "main"
                elif "faster_cosyvoice.server.cli" in cmd:
                    # fcv 本体不是 *_service.py，命令行是 python -m faster_cosyvoice.server.cli
                    key = "fcosyvoice"
                elif "audiocpp_server" in cmd:
                    # audio.cpp ggml 单二进制（非 Python），心跳由主服务 lifespan 代理上报
                    key = "audiocpp"
                else:
                    for tok in proc.info["cmdline"]:
                        if tok.endswith("_service.py"):
                            key = os.path.basename(tok)[:-len("_service.py")]
                            break
                if not key:
                    continue
                rss = proc.info["memory_info"].rss // (1024 * 1024) if proc.info["memory_info"] else 0
                g = groups.setdefault(key, {"pids": [], "ram_mb": 0})
                g["pids"].append(proc.info["pid"])
                g["ram_mb"] += rss
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception as e:
        system_logger.warning(f"【系统】子服务内存扫描失败: {e}")
    return groups


@router.get("/overview")
async def get_device_overview(_: Request = Depends(require_admin)):
    """设备管理页总览：主机资源 + 逐卡 GPU + 服务占用（显存/内存/进程）。

    聚合四路数据：
    1. psutil 主机 CPU / 内存 / 磁盘（项目所在分区 + outputs 目录）
    2. nvidia-smi 逐卡硬件显存（含外部进程）
    3. 服务注册表心跳（本项目服务 model_loaded / vram_used_mb / gpu_id）
    4. psutil 进程扫描（各服务 RSS 内存与 PID）
    """
    import psutil
    from backend.core.audio_utils import get_outputs_disk_usage

    # ---- 主机资源 ----
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage(os.path.abspath(os.sep))  # 根分区
    outputs_usage = get_outputs_disk_usage()

    host = {
        "hostname": os.uname().nodename,
        "cpu_percent": psutil.cpu_percent(interval=0.3),
        "cpu_count": psutil.cpu_count(),
        "cpu_count_logical": psutil.cpu_count(logical=True),
        "load_avg": [round(x, 2) for x in os.getloadavg()],
        "ram_total_gb": round(mem.total / 1024 ** 3, 2),
        "ram_used_gb": round(mem.used / 1024 ** 3, 2),
        "ram_percent": mem.percent,
        "swap_total_gb": round(swap.total / 1024 ** 3, 2),
        "swap_used_gb": round(swap.used / 1024 ** 3, 2),
        "disk_total_gb": round(disk.total / 1024 ** 3, 2),
        "disk_used_gb": round(disk.used / 1024 ** 3, 2),
        "disk_percent": round(disk.used / disk.total * 100, 1) if disk.total else 0,
        "uptime_hours": round(time.time() - psutil.boot_time(), 1) / 3600,
        "outputs": {
            "path": outputs_usage["path"],
            "file_count": outputs_usage["file_count"],
            "total_size_gb": round(outputs_usage["total_size_mb"] / 1024, 2),
            "oldest_file_hours": outputs_usage.get("oldest_file_hours"),
        },
    }

    # ---- GPU（复用 /system/gpu-occupancy 的聚合逻辑）----
    occupancy = await get_gpu_occupancy(_)
    gpus = occupancy["gpus"]

    # ---- 服务清单（注册表 ∪ 进程扫描）----
    HEARTBEAT_STALE = 120.0
    now = time.time()
    proc_groups = _service_ram_mb_by_pattern()
    services: List[Dict] = []

    def _push_service(sid: str, info: Dict, ram: int, pids: List[int]):
        hb_age = int(now - info.get("last_heartbeat", now))
        # 自动卸载倒计时：模型已加载时，距 idle_timeout 触发还剩多久（秒）。
        # None = 未加载（无需卸载）、信息不全（无 last_used_time）、
        # 或该服务无空闲卸载语义（idle_timeout=None，如 audiocpp 的 LRU 轮换）。
        # 注意只能用 is None 判断缺省：0 在历史版本里出现过（意为"无卸载"），
        # `or 900` 会把它误读成 900，导致设备页显示一个永不兑现的倒计时。
        idle_timeout = info.get("idle_timeout")
        if idle_timeout is None:
            idle_timeout = 900
        unload_in = None
        if (info.get("model_loaded") and info.get("last_used_time")
                and info.get("idle_timeout") is not None):
            unload_in = max(0, int(info["last_used_time"] + idle_timeout - now))
        services.append({
            "service_id": sid,
            "host": info.get("host"),
            "port": info.get("port"),
            "gpu_id": info.get("gpu_id") or "—",
            "model_loaded": info.get("model_loaded", False),
            "current_version": info.get("current_version"),
            "vram_used_mb": info.get("vram_used_mb", 0),
            "unload_in": unload_in,
            "ram_mb": ram,
            "pids": pids,
            "heartbeat_age": hb_age,
            "alive": bool(pids) or hb_age <= HEARTBEAT_STALE,
        })

    # 主服务进程单独一条（不在注册表里）
    main_proc = proc_groups.pop("main", None)
    if main_proc:
        _push_service("main（主服务）", {}, main_proc["ram_mb"], main_proc["pids"])

    for sid, info in _service_registry.items():
        g = proc_groups.pop(sid, None)
        ram = g["ram_mb"] if g else 0
        pids = g["pids"] if g else []
        _push_service(sid, info, ram, pids)

    # 进程扫描命中但注册表没有的服务（心跳断了或未注册）
    for sid, g in proc_groups.items():
        _push_service(f"{sid}（未注册）", {}, g["ram_mb"], g["pids"])

    # 稳定排序：主服务置顶，其余按 GPU 分组（同卡服务相邻，与上方逐卡卡片
    # 视图顺序呼应），同卡内按服务名；未知 GPU 与未注册服务沉底。
    # 不排序的话顺序是注册表 dict 的插入序（各子服务进程启动先后），
    # 每次重启都不一样。
    def _gpu_sort_key(s: Dict):
        gid = s.get("gpu_id", "unknown")
        try:
            gid_num = (0, int(gid))
        except (TypeError, ValueError):
            gid_num = (1, 0)  # unknown
        unregistered = (1, "未注册" in s["service_id"])
        return (unregistered, gid_num, s["service_id"])

    main_rows = [s for s in services if s["service_id"].startswith("main")]
    others = [s for s in services if not s["service_id"].startswith("main")]
    others.sort(key=_gpu_sort_key)
    services[:] = main_rows + others

    qs = task_queue.get_queue_status()
    return {
        "host": host,
        "gpus": gpus,
        "services": services,
        "task_running": occupancy["task_running"],
        "task_pending": occupancy["task_pending"],
        "can_clear_models": occupancy["can_clear_models"],
        "timestamp": now,
    }


class ServiceUnloadRequest(BaseModel):
    service_id: str


@router.post("/service/unload")
async def unload_subservice(req: ServiceUnloadRequest, _: Request = Depends(require_admin)):
    """管理员手动卸载子服务：转发对应 supervisor 的 /model/unload（杀 worker 释放整卡）。

    仅接受注册表内的服务，注册表里的 port 即 supervisor 端口。
    fcosyvoice 是独立实现但 /model/unload 接口语义一致，同一转发逻辑通用。
    """
    import requests as http_requests

    info = _service_registry.get(req.service_id)
    if not info:
        raise HTTPException(404, f"服务未注册: {req.service_id}")
    host = info.get("host") or "127.0.0.1"
    port = info.get("port")
    if not port:
        raise HTTPException(400, f"服务 {req.service_id} 未上报端口")
    if req.service_id == "fcosyvoice":
        # 兼容旧注册数据：心跳漏改期间注册表里的 port 可能还是 fcv 本体（8318），
        # /model/unload 在 supervisor（8319）上。新心跳已直接上报 8319，
        # 此覆盖幂等（两者解析结果一致），保留兜底
        from backend.config import FCOSYVOICE_SUPERVISOR_PORT
        port = FCOSYVOICE_SUPERVISOR_PORT
    if req.service_id == "audiocpp":
        # audiocpp 不是 supervisor 模式：它是独立 ggml 服务（8390），
        # 卸载端点是 /v1/models/unload（且需 --ui-management），
        # 与 supervisor 的 /model/unload 不同。逐模型卸载需带 {"id": ...}，
        # 设备页的「立即卸载」语义是清空全部已加载模型——遍历 /v1/models 逐个卸载。
        from backend.config import AUDIOCPP_HOST, AUDIOCPP_PORT
        try:
            models = await asyncio.to_thread(
                http_requests.get,
                f"http://{AUDIOCPP_HOST}:{AUDIOCPP_PORT}/v1/models",
                timeout=15,
            )
            loaded = [m["id"] for m in models.json().get("data", []) if m.get("loaded")]
        except Exception as e:
            raise HTTPException(502, f"获取 audio.cpp 已加载模型失败: {e}")
        unloaded, errors = [], []
        for mid in loaded:
            try:
                r = await asyncio.to_thread(
                    http_requests.post,
                    f"http://{AUDIOCPP_HOST}:{AUDIOCPP_PORT}/v1/models/unload",
                    json={"id": mid}, timeout=30)
                (unloaded if r.status_code == 200 else errors).append(mid)
            except Exception as e:
                errors.append(f"{mid}({e})")
        if errors:
            raise HTTPException(502, f"audio.cpp 部分模型卸载失败: {'; '.join(errors)}")
        info.update({"model_loaded": False, "vram_used_mb": 0, "gpu_id": None,
                     "last_used_time": None})
        return {"success": True, "detail": f"audio.cpp 已卸载 {len(unloaded)} 个模型"}

    try:
        resp = await asyncio.to_thread(
            http_requests.post,
            f"http://{host}:{port}/model/unload",
            timeout=30,
        )
    except Exception as e:
        raise HTTPException(502, f"卸载请求失败（服务 {req.service_id} @ {host}:{port}）: {e}")

    detail = {}
    try:
        detail = resp.json()
    except Exception:
        pass
    if resp.status_code != 200:
        # sovits 训练期间等守卫拒绝 → 400 原样透传语义
        raise HTTPException(
            resp.status_code, detail.get("detail") or f"服务返回 HTTP {resp.status_code}")

    system_logger.info(f"【设备管理】管理员手动卸载 {req.service_id}: {detail.get('detail', 'ok')}")
    # 乐观更新注册表：子服务心跳周期 60s，不主动刷的话设备页要等一分钟才翻成"未加载"
    info.update({
        "model_loaded": False,
        "vram_used_mb": 0,
        "gpu_id": None,
        "last_used_time": None,
    })
    return {"success": True, "detail": detail.get("detail", "worker 已卸载")}


# ==================== 近期事件（设备管理页日志卡片） ====================

# 事件行提取规则：(正则, 分类)。按行首时间戳过滤，只保留管理员关心的运维事件，
# 排除限流器清理、任务队列逐条调试等高频噪音。
_EVENT_PATTERNS = [
    # 服务生命周期
    (r"【服务启动】|【项目初始化】VersTTS 服务启动|【任务队列】处理器已启动|【任务处理器】所有处理器已注册", "startup"),
    (r"【服务关闭】|【信号捕获", "shutdown"),
    (r"【信号捕获·死亡现场】", "crash"),
    # 模型与显存
    (r"立即卸载 .*: |【设备管理】管理员手动卸载|OOM 自动卸载|OOM 显存不足|驱逐", "unload"),
    (r"【模型管理】|【模型预加载】", "model"),
    # 任务异常
    (r"任务失败 |任务处理器】.*失败|健康检查超时|服务未启动或无法连接", "task_error"),
    (r"批量清理了", "cleanup"),
    (r"【校验】.*未通过|已删除不合格音频", "verify_failed"),
]


@router.get("/events")
async def recent_events(limit: int = 50, _: Request = Depends(require_admin)):
    """提取主日志中的近期运维事件（供设备管理页日志卡片展示）。

    从 logs/main/app.log（活跃）与 app.log.1（轮转）倒序扫描，
    匹配管理事件模式后按时间倒序返回前 limit 条。
    """
    import re as _re
    from backend.config import LOGS_DIR

    log_files = [
        os.path.join(LOGS_DIR, "main", "app.log"),
        os.path.join(LOGS_DIR, "main", "app.log.1"),
    ]
    line_re = _re.compile(
        r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \| (\w+)\s*\| \S+\s*\| (.*)$")
    events: list = []
    try:
        for path in log_files:
            if not os.path.exists(path):
                continue
            # app.log.1 有 52MB，倒序读尾部：先取文件末尾 2MB 足够覆盖近期事件
            size = os.path.getsize(path)
            with open(path, "rb") as f:
                if size > 2 * 1024 * 1024:
                    f.seek(-2 * 1024 * 1024, os.SEEK_END)
                    f.readline()  # 跳过半行
                tail = f.read().decode("utf-8", errors="replace")
            for line in tail.splitlines():
                m = line_re.match(line.strip())
                if not m:
                    continue
                ts, level, msg = m.groups()
                category = None
                for pat, cat in _EVENT_PATTERNS:
                    if _re.search(pat, msg):
                        category = cat
                        break
                if not category:
                    continue
                # 压缩超长行（如含 JSON 的错误详情）
                if len(msg) > 200:
                    msg = msg[:200] + "…"
                events.append({
                    "time": ts, "level": level, "category": category, "message": msg,
                })
            if len(events) >= limit * 3:
                break  # 活跃文件已足够
        # 全局按时间倒序（文件间可能重叠轮转边界）
        events.sort(key=lambda e: e["time"], reverse=True)
        return {"events": events[:limit], "total_scanned": len(events)}
    except Exception as e:
        raise HTTPException(500, f"读取日志失败: {e}")
