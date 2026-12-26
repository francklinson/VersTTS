#!/usr/bin/env python3
"""
子服务懒加载时的 GPU 动态选卡

背景：
  子服务的 GPU 由 start_server.sh 在启动时经 CUDA_VISIBLE_DEVICES 钉死。
  本机为多项目共享 GPU，外部进程（vLLM 等）会动态占用/释放显存，服务运行
  数周后原卡可能已被占满，懒加载一触发就 OOM（且 OOM 驱逐机制只作用于
  本系统注册的服务，够不着外部进程）。

方案：
  每次模型懒加载前重新探测各候选卡空闲显存（nvidia-smi 系统级视角，
  含外部进程占用），选一张装得下（空闲 ≥ needed_mb）的卡，经
  torch.cuda.set_device() 切换默认设备后加载；心跳/注册表上报的 gpu_id
  同步更新为新物理卡号（OOM 驱逐按 gpu_id 分组，自动跟随）。

约束：
  - 运行期不能改自己进程的 CUDA_VISIBLE_DEVICES（CUDA context 已初始化），
    故候选卡列表由启动脚本通过 GPU_CANDIDATES 环境变量在启动时注入
    （同时写入 CUDA_VISIBLE_DEVICES 使进程可见多卡），物理卡号 ↔ 本地
    索引一一对应（见 local_index()）。
  - nvidia-smi subprocess 方案不依赖 pynvml（YuE 独立 venv 未装 pynvml），
    与 memory_utils.get_gpu_hardware_info() 同款。

线程安全：
  各服务的 load_model() 已有各自的串行锁，本模块自身无锁，由调用方保证
  不并发调用 ensure_gpu_for_load()。
"""

import os
import subprocess
import logging

logger = logging.getLogger("gpu_picker")


def _service_logger(service_name: str) -> logging.Logger:
    """选卡日志写入对应服务的日志器（各服务经 setup_service_logger 配置，
    写各自独立的 logs/services/xxx.log）。找不到则回退本模块日志器。"""
    for name in (f"{service_name}_service", service_name):
        lg = logging.getLogger(name)
        if lg.handlers:
            return lg
    return logger


# 物理卡空闲显存探测结果缓存秒数：同一次加载流程内多次探测（选卡 + OOM 重选）
# 间隔仅几秒，缓存过短会放大竞态（探测瞬间两个服务看到同一张空卡）；过长的
# 缓存在驱逐重试场景下会选到已失效的卡。10s 是折中。
_CACHE_TTL = 10
_cache = {"ts": 0.0, "free": {}, "neighbors": {}}

# 邻居进程显存预留（MB）：每张卡上除本进程外的每个 CUDA 进程都可能在未来
# 增长显存（如懒加载子服务首次触发模型加载）。选卡按
# 预测余量 = 空闲显存 − 邻居进程数 × 本预留 打分，避免选中
# 「瞬时最空但邻居扎堆」的卡——模型加载后被邻居挤爆，首次推理即 OOM
# （实例：fishspeech 选中空闲最大的 GPU0，加载后余量不足 300MB，推理即爆）。
_NEIGHBOR_RESERVE_MB = int(os.environ.get("GPU_NEIGHBOR_RESERVE_MB", "2000"))

# 本进程已选中的卡（物理卡号 + 本地索引）。每服务一个进程，模块级即可。
# torch.cuda.set_device 是线程局部状态：加载发生在某个工作线程时，其余
# 工作线程（uvicorn 默认线程池复用多线程）的默认设备仍是 cuda:0，新建
# 张量会落错卡（"Expected all tensors to be on the same device"）。
# 故除加载线程外，所有会在工作线程里触碰模型的入口（推理/卸载）都必须先
# 调 apply_picked_device() 对齐设备。
_picked = {"gpu": None, "local": None}


def get_picked_gpu():
    """返回本进程已选中的物理卡号（未选过为 None）。"""
    return _picked["gpu"]


def get_picked_local():
    """返回本进程已选中的本地卡索引 cuda:N 的 N（未选过为 None）。"""
    return _picked["local"]


def apply_picked_device():
    """在当前线程应用已选卡（set_device 的线程局部补丁）。

    服务内所有会在工作线程触碰模型的同步入口（推理/卸载）开头调用。
    未选过卡时是空操作（保持兼容：未接入选卡或单卡进程）。
    """
    if _picked["local"] is None:
        return
    import torch
    if torch.cuda.is_available():
        torch.cuda.set_device(_picked["local"])


def parse_candidates(env_var: str = "GPU_CANDIDATES") -> list:
    """解析候选卡列表环境变量，如 "0,1,5,7" → [0, 1, 5, 7]。

    未设置/非法时回退到 GPU_ID 单卡（兼容旧启动方式），再回退 [0]。
    """
    raw = os.environ.get(env_var, "").strip()
    if raw:
        try:
            cands = [int(x) for x in raw.split(",") if x.strip()]
            if cands:
                return cands
        except ValueError:
            pass
        logger.warning(f"【GPU选卡】{env_var}={raw!r} 非法，回退 GPU_ID")
    try:
        return [int(os.environ.get("GPU_ID", "0"))]
    except ValueError:
        return [0]


def query_free_mb(force: bool = False) -> dict:
    """查询各物理卡空闲显存（MB）及每卡邻居 CUDA 进程数。失败返回 ({}, {})。

    nvidia-smi 的 memory.free 是系统级视角（含其他进程），这正是选卡
    需要的——torch 视角只看到自己进程的占用。
    邻居进程数用于风险惩罚：邻居越多的卡未来显存波动风险越大。
    """
    import time
    now = time.time()
    if not force and _cache["free"] and now - _cache["ts"] < _CACHE_TTL:
        return _cache["free"], _cache["neighbors"]
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        free = {}
        for line in out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) != 2:
                continue
            try:
                free[int(parts[0])] = int(parts[1])
            except ValueError:
                continue  # 显存值异常（如 [N/A]）跳过该卡
        neighbors = query_neighbors()
        _cache["free"] = free
        _cache["neighbors"] = neighbors
        _cache["ts"] = now
        return free, neighbors
    except Exception as e:
        logger.warning(f"【GPU选卡】nvidia-smi 查询失败: {e}")
        return {}, {}


def query_total_mb() -> dict:
    """查询各物理卡总显存（MB）。失败返回 {}。

    用于 GPU 租约复核的「实测占用 = 总量 − 空闲」计算——固定 24000MB 假设
    在 48G 卡（A6000）或 80G 卡（A100）上会把真实占用低估 24-56GB，导致
    「占用已可见」的复核永远不过关（四轮评审第 2 项）。10s 缓存与 free 同步。
    """
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        total = {}
        for line in out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) != 2:
                continue
            try:
                total[int(parts[0])] = int(parts[1])
            except ValueError:
                continue
        return total
    except Exception as e:
        logger.warning(f"【GPU选卡】nvidia-smi 总量查询失败: {e}")
        return {}


def query_neighbors() -> dict:
    """统计每张物理卡上除本进程外的 CUDA 进程数。

    多项目共享 GPU 环境中，邻居进程（含本系统其它懒加载子服务）后续
    可能大幅增长显存（子服务首次加载模型），邻居数是未来占用风险的
    量化指标。查询失败返回 {}（视作无邻居信息，退回纯空闲量选卡）。
    """
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=gpu_uuid,pid",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        # 物理 index → uuid 映射
        idx_out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,uuid",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=5,
        )
        uuid_to_idx = {}
        for line in idx_out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) == 2:
                uuid_to_idx[parts[1]] = int(parts[0])
        my_pid = os.getpid()
        neighbors = {}
        for line in out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) != 2:
                continue
            uuid, pid = parts[0], parts[1]
            idx = uuid_to_idx.get(uuid)
            if idx is None:
                continue
            try:
                if int(pid) == my_pid:
                    continue  # 本进程不算自己的邻居
            except ValueError:
                continue
            neighbors[idx] = neighbors.get(idx, 0) + 1
        return neighbors
    except Exception as e:
        logger.warning(f"【GPU选卡】邻居进程查询失败: {e}")
        return {}


def local_index(physical_gpu: int, candidates: list) -> int:
    """物理卡号 → 进程内本地索引。

    启动脚本把候选卡写入 CUDA_VISIBLE_DEVICES（升序），本地 cuda:N 即
    candidates 升序去重后的第 N 项。
    """
    ordered = sorted(set(candidates))
    return ordered.index(physical_gpu)


def pick_free_gpu(service_name: str, needed_mb: int,
                  candidates: list, exclude: set = None) -> int:
    """在候选卡中选一张「装得下且风险最低」的卡。

    策略：硬门槛仍为瞬时空闲 ≥ needed_mb；在此之上按预测余量排序：
        预测余量 = 空闲显存 − 邻居进程数 × _NEIGHBOR_RESERVE_MB
    邻居扎堆的卡（如已挤了多个懒加载子服务的 GPU0）瞬时最空，但每个
    邻居后续都可能增长数 GB，模型加载后被挤爆，首次推理即 OOM。
    邻居信息不可用时退回纯空闲量排序（行为等同旧版）。
    exclude：OOM 重试时排除已失败的卡。
    返回物理卡号；无可用卡返回 None。
    """
    lg = _service_logger(service_name)
    exclude = exclude or set()
    free, neighbors = query_free_mb()
    if not free:
        lg.warning(f"【GPU选卡】{service_name}: 显存查询失败，回退候选首卡 {candidates[0]}")
        return candidates[0] if candidates else None
    best, best_margin = None, -10**9
    for g in set(candidates):
        if g in exclude or g not in free:
            continue
        if free[g] < needed_mb:
            continue
        # 邻居信息缺失（查询失败）时按 0 邻居处理，退回纯空闲量排序
        margin = free[g] - neighbors.get(g, 0) * _NEIGHBOR_RESERVE_MB
        if margin > best_margin:
            best, best_margin = g, margin
    if best is None:
        detail = ", ".join(
            f"GPU{g}:{free.get(g, '?')}MB"
            + (f"/{neighbors[g]}邻" if g in neighbors else "")
            for g in sorted(candidates))
        lg.warning(
            f"【GPU选卡】{service_name}: 无候选卡满足 {needed_mb}MB "
            f"(候选 [{detail}], 排除 {sorted(exclude) or '无'})")
    return best


def ensure_gpu_for_load(service_name: str, needed_mb: int, exclude=None) -> int:
    """懒加载前调用：选卡 + 切换默认设备，返回物理卡号。

    exclude：OOM 重试时传入已失败的卡号集合，避免重选同一张卡。
    选卡失败（所有候选卡都装不下）返回 None，调用方应抛出明确的
    「显存不足」错误（此时走 OOM 驱逐重试已无意义——驱逐够不着外部进程，
    候选卡内也没有可驱逐对象）。

    本函数不做锁保护：调用方（各服务 load_model）已有串行锁。
    """
    import torch

    lg = _service_logger(service_name)
    candidates = parse_candidates()
    free, neighbors = query_free_mb()
    gpu = pick_free_gpu(service_name, needed_mb, candidates, exclude=exclude)
    if gpu is None:
        return None

    if torch.cuda.is_available():
        idx = local_index(gpu, candidates)
        torch.cuda.set_device(idx)
        _picked["gpu"] = gpu
        _picked["local"] = idx
        lg.info(
            f"【GPU选卡】{service_name}: 候选 {candidates} → 选中 GPU {gpu} "
            f"(空闲 {free.get(gpu, '?')}MB, 邻居 {neighbors.get(gpu, '?')}个, 需 {needed_mb}MB)")
    return gpu


def query_self_vram_mb() -> int:
    """查本进程（含子进程）在 nvidia-smi 里的真实显存占用（MB）。

    心跳/状态上报专用。旧实现用 torch.cuda.memory_allocated()，有两个坑：
      1. 只统计当前线程默认设备上的活跃张量——动态选卡后模型在别的卡上，
         主线程心跳测的是另一张卡，报 0（设备管理页显存列显示"—"）；
      2. 张量已删但缓存块未释放（如推理 OOM 后 traceback 持引用）时，
         memory_allocated 归零而 nvidia-smi 仍占数 GB，上报失真。
    nvidia-smi 按进程统计是系统级视角，天然规避两者。查询失败返回 0。
    """
    my_pid = os.getpid()
    pids = [my_pid]
    try:
        import psutil
        pids.extend(p.pid for p in psutil.Process(my_pid).children(recursive=True))
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        total = 0
        for line in out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) != 2:
                continue
            try:
                if int(parts[0]) in pids:
                    total += int(parts[1])
            except ValueError:
                continue
        return total
    except Exception:
        return 0


def purge_gpu_caches() -> None:
    """卸载模型后无条件清扫 GPU 缓存（gc + empty_cache 全设备）。

    旧 unload_model 的 `if model is None: return` 早退陷阱：推理异常后模型
    引用可能已被异常路径清掉（或残留在已结束线程的 traceback 里），但缓存
    块仍挂在卡上；此后再调 unload_model 会因模型变量为 None 直接返回，
    数 GB 僵尸缓存永远无人清理（实例：dasheng 冒烟测试 OOM 后 10.4GB
    钉在 GPU1 半天，页面却显示 model_loaded=false）。
    torch 2.8 的 empty_cache() 清所有设备的缓存，无需按设备指定。
    无 CUDA 环境时是空操作。
    """
    import gc
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
