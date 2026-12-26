#!/usr/bin/env python3
"""
GPU 卡分配中心（主进程多卡化）

背景：
  8 个本地引擎原本被 CUDA_VISIBLE_DEVICES 钉在主进程单卡，全局串行。
  多卡化后主进程可见 N 张卡（由 start_server.sh 动态选出最空闲的若干张），
  本地引擎分散到不同卡，实现跨引擎并行。

核心概念：
  - 物理卡号：nvidia-smi 看到的卡号（0~7）
  - 本地索引：进程内 CUDA_VISIBLE_DEVICES 重映射后的编号（cuda:0/1/2...）
  - 槽位(slot)：逻辑分组号。start_server.sh 按空闲显存降序选出物理卡，
    写入 CUDA_VISIBLE_DEVICES，使 slot N == 本地 cuda:N == 第 N 空闲的物理卡。
    三者一一对应，引擎代码只需用本地 cuda:N 即可。

配置：
  环境变量 ENGINE_GPU_SLOTS（JSON）：本地引擎 key → 槽位号。
  默认 4 个已实现引擎各占一槽：
    {"dotstts":0, "voxcpm":1, "qwen3tts":2, "indextts":3}
  未在映射中的引擎（openvoice/chattts/f5tts/fireredtts 等未实现）回退到槽位 0。

线程安全：
  dotstts 等依赖 torch.cuda.set_device(N)（进程级全局状态）控制设备，
  多线程并发加载不同卡会串台。故提供 load_lock() 串行化模型加载。
  加载完成后各模型用已固定的 self.device 推理，不再依赖当前默认设备，
  推理可安全并发。
"""

import os
import json
import threading
from typing import Dict, Optional

from backend.logger_config import system_logger

# 默认槽位分配：4 个已实现本地引擎各占一槽（slot0~3）
# slot N 对应 CUDA_VISIBLE_DEVICES 重映射后的本地 cuda:N
DEFAULT_ENGINE_GPU_SLOTS: Dict[str, int] = {
    "dotstts": 0,
    "voxcpm": 1,
    "qwen3tts": 2,
    "indextts": 3,
    # qwen3tts 有三个变体 key，统一归到 qwen3tts 的槽位
    "qwen3tts_1.7B_Base": 2,
    "qwen3tts_1.7B_CustomVoice": 2,
    "qwen3tts_1.7B_VoiceDesign": 2,
}

# 物理卡号列表，由 start_server.sh 按空闲降序选出并写入 CUDA_VISIBLE_DEVICES。
# 例如 "2,3,6,7" → slot0=物理卡2, slot1=物理卡3, slot2=物理卡6, slot3=物理卡7
# 进程内通过 CUDA_VISIBLE_DEVICES 自动重映射，本地 cuda:N == slot N。
_PHYSICAL_GPUS: Optional[list] = None
_ENGINE_SLOTS: Optional[Dict[str, int]] = None
_LOAD_LOCK = threading.Lock()


def _init() -> None:
    """惰性初始化（首次调用时解析环境变量）"""
    global _PHYSICAL_GPUS, _ENGINE_SLOTS
    if _PHYSICAL_GPUS is not None:
        return

    # 解析 CUDA_VISIBLE_DEVICES → 物理卡列表（按写入顺序，即空闲降序）
    cvd = os.environ.get("CUDA_VISIBLE_DEVICES", "").strip()
    if cvd:
        _PHYSICAL_GPUS = [g.strip() for g in cvd.split(",") if g.strip()]
    else:
        _PHYSICAL_GPUS = ["0"]

    # 解析 ENGINE_GPU_SLOTS
    slots_json = os.environ.get("ENGINE_GPU_SLOTS", "")
    if slots_json:
        try:
            _ENGINE_SLOTS = {k: int(v) for k, v in json.loads(slots_json).items()}
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            system_logger.warning(f"【GPU分配】ENGINE_GPU_SLOTS 解析失败，用默认值: {e}")
            _ENGINE_SLOTS = dict(DEFAULT_ENGINE_GPU_SLOTS)
    else:
        _ENGINE_SLOTS = dict(DEFAULT_ENGINE_GPU_SLOTS)

    system_logger.info(
        f"【GPU分配】物理卡(CUDA_VISIBLE_DEVICES)={_PHYSICAL_GPUS}, "
        f"引擎槽位={_ENGINE_SLOTS}"
    )


def get_engine_slot(engine_key: str) -> int:
    """获取引擎的槽位号（== 本地 cuda:N）。未配置的引擎回退槽位 0。"""
    _init()
    return _ENGINE_SLOTS.get(engine_key, 0)


def get_engine_local_index(engine_key: str) -> int:
    """
    获取引擎应使用的本地 CUDA 索引（用于 device=f"cuda:{N}" 或 set_device(N)）。
    本地索引 == 槽位号（CUDA_VISIBLE_DEVICES 已按 slot 顺序排列）。
    """
    return get_engine_slot(engine_key)


def get_engine_physical_gpu(engine_key: str) -> str:
    """获取引擎所在的物理卡号（用于心跳/驱逐上报，对齐其它进程的卡号视角）。"""
    _init()
    slot = get_engine_slot(engine_key)
    if slot < len(_PHYSICAL_GPUS):
        return _PHYSICAL_GPUS[slot]
    return _PHYSICAL_GPUS[0] if _PHYSICAL_GPUS else "0"


def get_all_physical_gpus() -> list:
    """获取主进程可见的所有物理卡号列表。"""
    _init()
    return list(_PHYSICAL_GPUS)


def load_lock() -> threading.Lock:
    """
    模型加载全局锁。
    保护依赖 torch.cuda.set_device(N) 的引擎（如 dotstts）在并发加载时不串台。
    加载不频繁，串行化代价可接受。
    """
    return _LOAD_LOCK
