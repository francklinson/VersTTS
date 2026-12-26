#!/usr/bin/env python3
"""
服务注册与 GPU 资源管理路由

功能：
- 服务注册/注销：独立服务启动时注册，关闭时注销
- 心跳上报：各服务定期上报模型状态和显存占用
- OOM 驱逐：某服务加载模型 OOM 时，按 LRU 顺序驱逐同 GPU 上其他模型
"""

import time
import asyncio
import logging
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional, Dict, List

logger = logging.getLogger(__name__)

router = APIRouter()

# ========== 服务注册表 ==========
# P3（统一集群管理）：注册表升级为 Registry v2（backend/core/cluster.py）
# —— 持久化 run/registry.json + 状态机（loading/loaded/idle/stale/suspect）
# + 对账循环。本文件路由签名与响应格式不变，子服务心跳客户端零改动。
# _service_registry 保留为指向 Registry v2 的别名（lifespan 代理心跳等直接引用）。
from backend.core.cluster import registry as _registry_v2
from backend.core.cluster import registry as _service_registry


class RegisterRequest(BaseModel):
    service_id: str
    host: str
    port: int
    gpu_id: Optional[str] = None  # None = 未占卡（supervisor 空闲态）


class UnregisterRequest(BaseModel):
    service_id: str
    generation: Optional[int] = None   # 租约世代号（五轮评审第2项）：携带时
                                       # 精确清该世代，未携带只清死记录


class HeartbeatRequest(BaseModel):
    service_id: str
    model_loaded: bool = False
    current_version: Optional[str] = None
    vram_used_mb: int = 0
    last_used_time: Optional[float] = None
    # None = 无空闲卸载语义（服务自带卸载策略，如 audiocpp 的 LRU 轮换）。
    # 0 视为非法值（历史上有服务传过 0，被 `or 900` 兜底误读为 900）。
    idle_timeout: Optional[int] = 900
    gpu_id: Optional[str] = None  # None = 未占卡（worker 未运行）
    host: Optional[str] = None
    port: Optional[int] = None
    generation: Optional[int] = None   # 租约世代号（七轮评审第3项）：驱逐时
                                       # 按实例身份精确清理，不再按名强清


class EvictRequest(BaseModel):
    gpu_id: str
    exclude_service: str
    needed_mb: int = 3000


# ========== 注册/注销 ==========

@router.post("/register")
async def register_service(req: RegisterRequest):
    """服务注册"""
    await asyncio.to_thread(
        _registry_v2.register, req.service_id, req.host, req.port, req.gpu_id)
    logger.info(f"【服务注册】{req.service_id} | GPU: {req.gpu_id} | 地址: {req.host}:{req.port}")
    return {"success": True}


@router.post("/unregister")
async def unregister_service(req: UnregisterRequest):
    """服务注销（二轮评审第 2 项：同步解除该服务的租约与确认占用——
    supervisor 空闲自杀路径只发 unregister，若不在此联动，confirmed 会泄漏。
    五轮评审第 2 项：携带 generation 时精确清自己的世代；未携带时旧格式
    语义只清死记录，不删活跃租约）"""
    from backend.core.gpu_lease import arbiter, LEASE_ENABLED
    if LEASE_ENABLED:
        await asyncio.to_thread(
            arbiter.release_by_service, req.service_id, req.generation)
    info = _service_registry.pop(req.service_id, None)
    if info is not None:
        logger.info(f"【服务注销】{req.service_id} | GPU: {info.get('gpu_id')}")
    return {"success": True}


# ========== 心跳 ==========

@router.post("/heartbeat")
async def heartbeat(req: HeartbeatRequest):
    """心跳上报"""
    # P4 租约联动（二轮评审第 3 项归一化）：worker 空闲卸载（gpu_id=None）
    # 解除确认占用；model_loaded 且 confirm 曾丢失 → 租约就地转 confirmed；
    # 换卡重载迁移占用记录。GPU_LEASE=off 时为无操作。
    from backend.core.gpu_lease import arbiter, LEASE_ENABLED
    hb_gen = req.generation
    if LEASE_ENABLED:
        # 八轮评审第1项：心跳携带世代身份，清理动作精确匹配
        await asyncio.to_thread(arbiter.note_heartbeat, req.service_id,
                                req.gpu_id, req.model_loaded, req.generation)
        # 九轮评审第1项：注册表身份写入前向仲裁器核对——
        # 仲裁器持有更新的世代时，旧心跳的 generation 不得写回
        # （否则下一次驱逐拿到错误身份，漏清当前持有者）。
        arb_gen = await asyncio.to_thread(
            arbiter.current_generation, req.service_id)
        if arb_gen is not None and hb_gen is not None and arb_gen != hb_gen:
            # 评审 2567602 #112 高危：旧实现只把 generation 替换成仲裁器的新世代，
            # 但仍写入本次（旧实例）心跳的 gpu_id/model_loaded——注册表条目变成
            # 「gpu 属旧实例、世代属新实例」的混搭身份；驱逐拿混搭世代清理时
            # 可能误删另一张卡上仍在运行的新世代确认占用（额度误还→超卖）。
            # 旧实例的心跳不得更新注册表身份字段，直接跳过。
            logger.info(
                f"【心跳】{req.service_id} 世代不一致 hb={hb_gen} arb={arb_gen}"
                f"（旧实例心跳），跳过注册表身份更新")
            return {"success": True, "stale_generation": True}
    resp = await asyncio.to_thread(
        lambda: _registry_v2.heartbeat(
            req.service_id,
            model_loaded=req.model_loaded,
            current_version=req.current_version,
            vram_used_mb=req.vram_used_mb,
            last_used_time=req.last_used_time,
            idle_timeout=req.idle_timeout,
            gpu_id=req.gpu_id,
            host=req.host,
            port=req.port,
            generation=hb_gen,   # 七轮评审第3项：注册表记录实例身份
        ))
    return resp


# ========== OOM 驱逐 ==========

@router.post("/evict")
async def evict_service(req: EvictRequest):
    """
    驱逐同 GPU 上最久未使用的模型，为新模型腾出显存

    按 LRU (Least Recently Used) 顺序驱逐，直到释放足够显存或无可驱逐服务
    支持驱逐独立服务（HTTP 调用 /model/unload）和主进程内模型（model_manager.unload）
    """
    import requests as http_requests

    # 找到同 GPU 上的其他已加载模型的服务，按 last_used_time 排序（最久未用的在前）
    # P3：stale/suspect 条目不进驱逐候选——其注册数据可能已失真（进程死了没注销），
    # 对它发 /model/unload 必然失败且浪费驱逐窗口；其 GPU 占用以 nvidia-smi 实测为准。
    same_gpu_services = []
    for sid, info in _service_registry.items():
        if sid == req.exclude_service:
            continue
        if info.get("gpu_id") != req.gpu_id:
            continue
        if not info.get("model_loaded", False):
            continue
        if info.get("state") in ("stale", "suspect"):
            continue
        same_gpu_services.append((sid, info))

    # 按 last_used_time 升序排列（最久未用的优先驱逐）
    same_gpu_services.sort(key=lambda x: x[1].get("last_used_time") or 0)

    evicted_services = []
    freed_mb = 0

    for sid, info in same_gpu_services:
        if freed_mb >= req.needed_mb:
            break

        try:
            logger.info(f"【OOM驱逐】正在驱逐 {sid} (GPU: {req.gpu_id}, 已释放: {freed_mb}MB/{req.needed_mb}MB)")

            if sid.startswith("main_"):
                # 主进程内模型：通过 model_manager 卸载。卸载大模型时的显存释放与 GC
                # 可能耗时较长，同步调用会阻塞事件循环（与独立服务路径不一致，驱逐期间
                # 卡住 /health、/tasks/list 等请求），故同样丢到线程池执行。
                model_key = sid[len("main_"):]
                from backend.core.model_manager import model_manager
                ok = await asyncio.to_thread(model_manager.unload, model_key)
                if ok:
                    freed_mb += info.get("vram_used_mb", 0)
                    evicted_services.append(sid)
                    _registry_v2.mark_unloaded(sid)   # 评审 2567602 #209：走状态机 API（state 转 idle + 落盘），不再裸改内部 dict
                    logger.info(f"【OOM驱逐】主进程模型 {sid} 已卸载，释放约 {info.get('vram_used_mb', 0)}MB")
                else:
                    logger.warning(f"【OOM驱逐】主进程模型 {sid} 卸载失败")
            else:
                # 独立服务：通过 HTTP 调用 /model/unload
                host = info.get("host", "127.0.0.1")
                port = info.get("port", 0)
                # 十轮评审第 1 项：驱逐身份必须在**发卸载请求之前**拍快照。
                # 卸载请求在途期间同名可能换代（旧心跳写回、新一代申请），
                # 完成后再查"当前世代"拿到的是新一代的身份——会把新租约当
                # 成待清理对象（评审复现：注册表指向 g1，仲裁器已持有 g2
                # confirmed，清理的是 g2）。清理对象是"这次卸载的实例"：
                # 优先用被驱逐实例自己上报的世代号（/model/unload 响应的
                # generation 字段，supervisor 返回它实际杀掉的 worker 的
                # 世代——不可变的(实例, 租约)标识）；旧版 supervisor / 独立
                # 服务无此字段时回退驱逐前快照。
                snap_gen = (info.get("generation")
                            if isinstance(info, dict) else None)
                # 同步 requests.post 在 async 端点中会阻塞事件循环（timeout=15s），
                # 丢到线程池执行，避免驱逐期间卡住 /health、/tasks/list 等请求。
                resp = await asyncio.to_thread(
                    http_requests.post,
                    f"http://{host}:{port}/model/unload",
                    None,  # data 参数位置（无 body）
                    timeout=15,
                )
                if resp.status_code == 200:
                    freed_mb += info.get("vram_used_mb", 0)
                    evicted_services.append(sid)
                    _registry_v2.mark_unloaded(sid)   # 评审 2567602 #209
                    # 同步解除该服务的确认占用（评审第1项：驱逐后立即还额度，
                    # 不等下一次心跳 gpu_id=None）。
                    # 七轮评审第3项：驱逐按实例身份（世代号）精确清理。
                    # 八轮评审第3项：注册表无世代信息时不 force，退化为死记录清理。
                    evict_gen = snap_gen
                    try:
                        reported = resp.json().get("generation")
                        if reported is not None:
                            evict_gen = reported
                    except Exception as e:
                        # 评审 2567602 #221：回退快照时留可追溯日志，不静默吞异常
                        logger.debug(
                            f"【OOM驱逐】{sid} 卸载响应无 generation 字段，"
                            f"回退快照 gen={snap_gen}: {e}")
                    from backend.core.gpu_lease import arbiter, LEASE_ENABLED
                    if LEASE_ENABLED:
                        await asyncio.to_thread(
                            arbiter.release_by_service, sid, evict_gen)
                    logger.info(f"【OOM驱逐】{sid} 已卸载，释放约 {info.get('vram_used_mb', 0)}MB"
                                f"（快照 gen={snap_gen}, 实例上报 gen={evict_gen}）")
                else:
                    logger.warning(f"【OOM驱逐】{sid} 卸载失败: {resp.status_code}")
        except Exception as e:
            logger.warning(f"【OOM驱逐】{sid} 卸载请求失败: {e}")

    logger.info(f"【OOM驱逐】完成 | 驱逐: {evicted_services} | 释放: {freed_mb}MB")
    return {
        "success": True,
        "evicted_services": evicted_services,
        "freed_mb": freed_mb,
    }


# ========== 查询 ==========

@router.get("/list")
async def list_services():
    """列出所有已注册服务"""
    now = time.time()
    result = {}
    for sid, info in _service_registry.items():
        result[sid] = {
            **info,
            "heartbeat_age": int(now - info.get("last_heartbeat", now)),
        }
    return result


@router.get("/status")
async def services_status():
    """服务总览：按 GPU 分组显示模型加载状态和显存占用"""
    gpu_groups: Dict[str, list] = {}
    for sid, info in _service_registry.items():
        gpu_id = info.get("gpu_id") or "unknown"  # None = 未占卡
        if gpu_id not in gpu_groups:
            gpu_groups[gpu_id] = []
        gpu_groups[gpu_id].append({
            "service_id": sid,
            "model_loaded": info.get("model_loaded", False),
            "current_version": info.get("current_version"),
            "vram_used_mb": info.get("vram_used_mb", 0),
            "last_used_time": info.get("last_used_time"),
        })

    # 计算每个 GPU 的总显存占用
    result = {}
    for gpu_id, services in gpu_groups.items():
        total_vram = sum(s["vram_used_mb"] for s in services)
        result[gpu_id] = {
            "services": services,
            "total_vram_used_mb": total_vram,
        }
    return result


# ========== 主进程内模型管理 ==========

class MainModelUnloadRequest(BaseModel):
    model_key: str  # 模型 key，如 "chattts", "qwen3tts_1.7B_Base" 等


@router.post("/main/unload")
async def main_model_unload(req: MainModelUnloadRequest):
    """卸载主进程内指定的模型"""
    from backend.core.model_manager import model_manager

    if model_manager.unload(req.model_key):
        # 同步更新注册表
        sid = f"main_{req.model_key}"
        if sid in _service_registry:
            _service_registry[sid]["model_loaded"] = False
            _service_registry[sid]["vram_used_mb"] = 0
        return {"success": True, "message": f"模型 {req.model_key} 已卸载"}
    else:
        return {"success": False, "message": f"模型 {req.model_key} 未加载或卸载失败"}


@router.get("/main/status")
async def main_model_status():
    """获取主进程内所有模型的状态"""
    from backend.core.model_manager import model_manager
    return model_manager.get_status()


@router.post("/main/unload_all")
async def main_model_unload_all():
    """卸载主进程内所有模型"""
    from backend.core.model_manager import model_manager
    model_manager.unload_all()
    # 同步更新注册表
    for sid in list(_service_registry.keys()):
        if sid.startswith("main_"):
            _service_registry[sid]["model_loaded"] = False
            _service_registry[sid]["vram_used_mb"] = 0
    return {"success": True, "message": "所有主进程模型已卸载"}


# =====================================================================
# P3 Lifecycle 查询 API（设计 §2.2c 的 GET 部分）
# start/stop 仍由 start_server.sh 执行（主服务不 fork 业务进程），
# 但脚本后续改为「调 API → 等待 → 报告」（P5）。
# =====================================================================

@router.get("/cluster/events")
async def cluster_events(limit: int = 50):
    """注册表事件日志（register/stale/purge/recover 等，最近 200 条滚动）"""
    from backend.core.cluster import registry as reg
    return {"events": reg.events(limit=limit)}


@router.get("/cluster/services")
async def cluster_services():
    """目录 + 注册表 + 运行态 合并视图（设备页统一数据源）"""
    from backend.core.cluster import catalog, registry as reg
    import requests as _rq

    svcs = catalog.active()
    now = time.time()

    async def _probe(svc):
        sid = svc["id"]
        info = reg.get(sid) or {}
        # 运行态探测（2s 超时）；评审 2567602 #354：逐个串行 await 最坏
        # 服务数×2s，设备页刷新会长时间阻塞——改为 gather 并发，
        # 总耗时收敛到约一个探测超时。
        alive = False
        try:
            h, p = info.get("host") or "127.0.0.1", info.get("port") or svc.get("port")
            if p:
                r = await asyncio.to_thread(
                    _rq.get, f"http://{h}:{p}/health", timeout=2)
                alive = r.status_code == 200
        except Exception:
            pass
        return {
            "id": sid,
            "kind": svc["kind"],
            "port": svc.get("port"),
            "worker_port": svc.get("worker_port"),
            "notes": svc.get("notes", ""),
            "registry": {
                "state": info.get("state"),
                "gpu_id": info.get("gpu_id"),
                "model_loaded": info.get("model_loaded", False),
                "vram_used_mb": info.get("vram_used_mb", 0),
                "heartbeat_age": int(now - info.get("last_heartbeat", now)) if info else None,
            },
            "alive": alive,
        }

    out = await asyncio.gather(*[_probe(s) for s in svcs])
    return {"services": list(out)}


# =====================================================================
# P4 GPU Arbiter —— 租约制选卡 API（设计 §2.2b）
# 竞态消除：acquire 划走配额后，并发请求立即看到该卡不可用。
# supervisor 侧可用性优先降级：主服务不可达/超时(2s)时回退本地 gpu_picker；
# 环境变量 GPU_LEASE=off 整体关闭（灰度开关 + 一键回滚）。
# =====================================================================

from pydantic import Field

class GpuAcquireRequest(BaseModel):
    service_id: str
    needed_mb: int = Field(gt=0)
    exclude: List[int] = []
    gpu_count: int = 1
    candidates: Optional[List[int]] = None   # None = 由 Arbiter 读默认候选


class GpuLeaseRequest(BaseModel):
    lease_id: str
    extend_seconds: int = 300


class GpuReleaseRequest(BaseModel):
    lease_id: Optional[str] = None
    service_id: Optional[str] = None          # 二选一；按服务清租防泄漏
    generation: Optional[int] = None          # 世代号（四轮评审第1项）：精确匹配，
                                              # 旧世代迟到清理对新世代无操作
    confirm: bool = False                     # True=就绪转确认占用（评审第1项）


@router.post("/gpu/acquire")
async def gpu_acquire(req: GpuAcquireRequest):
    from backend.core.gpu_lease import arbiter, LEASE_ENABLED
    if not LEASE_ENABLED:
        return {"disabled": True, "detail": "GPU_LEASE=off"}
    lease = await asyncio.to_thread(
        arbiter.acquire, req.service_id, req.needed_mb,
        exclude=req.exclude, gpu_count=req.gpu_count,
        candidates=req.candidates, log=logger)
    if lease is None:
        # 409 + 各卡详情（设计约定），调用方据此触发 OOM 驱逐
        from backend.core.gpu_lease import query_free_mb
        free, neighbors = query_free_mb()
        detail = {str(g): {"free_mb": free.get(g), "neighbors": neighbors.get(g, 0)}
                  for g in sorted(set(free))}
        raise HTTPException(status_code=409, detail={"message": "无可用卡", "gpus": detail})
    return {"gpu_id": lease.gpu_id, "lease_id": lease.lease_id,
            "generation": lease.generation, "expires_at": lease.expires_at}


@router.post("/gpu/release")
async def gpu_release(req: GpuReleaseRequest):
    from backend.core.gpu_lease import arbiter, LEASE_ENABLED
    if not LEASE_ENABLED:
        return {"success": True, "disabled": True}
    if req.confirm and req.lease_id:
        # 就绪路径：租约转确认占用（generation 精确匹配，防旧世代误删）
        return await asyncio.to_thread(
            arbiter.release, req.lease_id, True, req.generation)
    if req.service_id:
        # 死亡路径（kill）：按服务清租约 + 确认占用（二轮评审第2项闭环）；
        # generation 携带时精确匹配，旧世代迟到清理对新世代无操作（四轮第1项）
        return await asyncio.to_thread(
            arbiter.release_by_service, req.service_id, req.generation)
    if req.lease_id:
        return await asyncio.to_thread(
            arbiter.release, req.lease_id, False, req.generation)
    return {"success": False, "detail": "lease_id 或 service_id 至少一个"}


@router.post("/gpu/heartbeat_lease")
async def gpu_heartbeat_lease(req: GpuLeaseRequest):
    from backend.core.gpu_lease import arbiter
    return await asyncio.to_thread(arbiter.heartbeat_lease, req.lease_id, req.extend_seconds)


@router.get("/cluster/gpus")
async def cluster_gpus():
    """每卡：nvidia-smi 数字 + 持有租约的服务（设计 §2.2c）"""
    from backend.core.gpu_lease import arbiter, query_free_mb
    free, neighbors = query_free_mb()
    snap = arbiter.snapshot()
    leases_by_gpu = {}
    for l in snap["leases"]:
        leases_by_gpu.setdefault(str(l["gpu_id"]), []).append(l["service_id"])
    return {
        "lease_enabled": snap["enabled"],
        "gpus": {
            str(g): {"free_mb": free.get(g), "neighbors": neighbors.get(g, 0),
                     "lease_holders": leases_by_gpu.get(str(g), [])}
            for g in sorted(free)
        },
    }
