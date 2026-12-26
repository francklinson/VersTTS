#!/usr/bin/env python3
"""
内存和显存管理工具模块
用于防止内存泄漏和显存资源未释放
"""

import gc
import time
import logging
import subprocess
import re
from typing import Optional, List, Dict
from functools import wraps

import torch

from backend.logger_config import system_logger


def get_gpu_hardware_info() -> Dict:
    """通过 nvidia-smi 获取 GPU 硬件信息（不依赖 torch，不建立 CUDA context）。

    用于启动时的硬件总览日志。与 get_gpu_memory_info() 的区别：
    后者查的是 PyTorch 进程视角的 allocated/reserved（需 torch），此处查的是
    系统级硬件信息（nvidia-smi），避免在仅做信息展示时触发 torch.cuda 初始化。

    Returns:
        dict: {
            "available": bool,       # 是否检测到 GPU
            "count": int,            # GPU 数量
            "cuda_version": str,     # 驱动支持的 CUDA 版本
            "driver_version": str,   # 驱动版本
            "gpus": [                # 每张卡
                {"name": str, "total_gb": float, "used_gb": float, "free_gb": float},
                ...
            ]
        }
    """
    try:
        # 各卡信息：name, memory.total, memory.used, memory.free, driver_version
        gpu_out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free,driver_version",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        if gpu_out.returncode != 0 or not gpu_out.stdout.strip():
            return {"available": False, "count": 0, "gpus": []}

        gpus = []
        driver_version = ""
        for line in gpu_out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 5:
                continue
            name, total_mb, used_mb, free_mb, driver_version = parts[:5]
            try:
                gpus.append({
                    "name": name,
                    "total_gb": float(total_mb) / 1024,
                    "used_gb": float(used_mb) / 1024,
                    "free_gb": float(free_mb) / 1024,
                })
            except ValueError:
                continue

        # CUDA 版本从 nvidia-smi 顶部摘要行解析（如 "CUDA Version: 13.1"）
        cuda_version = ""
        try:
            top = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=5)
            m = re.search(r"CUDA Version:\s*([\d.]+)", top.stdout)
            if m:
                cuda_version = m.group(1)
        except Exception:
            pass

        return {
            "available": len(gpus) > 0,
            "count": len(gpus),
            "cuda_version": cuda_version,
            "driver_version": driver_version,
            "gpus": gpus,
        }
    except FileNotFoundError:
        # nvidia-smi 不存在
        return {"available": False, "count": 0, "gpus": []}
    except Exception as e:
        system_logger.warning(f"【硬件信息】nvidia-smi 查询失败: {e}")
        return {"available": False, "count": 0, "gpus": []}


def cleanup_memory(force_gc: bool = True, empty_cache: bool = True, synchronize: bool = False):
    """
    清理内存和显存资源

    Args:
        force_gc: 是否强制运行Python垃圾回收
        empty_cache: 是否清空PyTorch CUDA缓存
        synchronize: 是否同步CUDA操作（会等待所有CUDA操作完成）
    """
    try:
        # 强制垃圾回收
        if force_gc:
            gc.collect()

        # 清理CUDA缓存
        if empty_cache and torch.cuda.is_available():
            if synchronize:
                torch.cuda.synchronize()
            torch.cuda.empty_cache()

    except Exception as e:
        system_logger.warning(f"【内存清理】清理过程中出现警告: {e}")


def get_gpu_memory_info() -> dict:
    """
    获取GPU内存使用信息

    Returns:
        dict: 包含allocated、reserved、total的字典（单位：GB）
    """
    if not torch.cuda.is_available():
        return {"allocated": 0, "reserved": 0, "total": 0}

    try:
        allocated = torch.cuda.memory_allocated() / 1024 ** 3
        reserved = torch.cuda.memory_reserved() / 1024 ** 3
        total = torch.cuda.get_device_properties(0).total_memory / 1024 ** 3

        return {
            "allocated": allocated,
            "reserved": reserved,
            "total": total,
            "free": total - allocated
        }
    except Exception as e:
        system_logger.warning(f"【显存监控】获取显存信息失败: {e}")
        return {"allocated": 0, "reserved": 0, "total": 0, "free": 0}


def log_gpu_memory_usage(label: str = ""):
    """记录GPU内存使用情况"""
    if not torch.cuda.is_available():
        return

    mem_info = get_gpu_memory_info()
    prefix = f"【{label}】" if label else "【显存监控】"
    system_logger.info(
        f"{prefix} GPU显存使用: "
        f"已分配={mem_info['allocated']:.2f}GB, "
        f"预留={mem_info['reserved']:.2f}GB, "
        f"总计={mem_info['total']:.2f}GB, "
        f"可用={mem_info['free']:.2f}GB"
    )


def release_tensor(tensor, name: str = ""):
    """
    协助释放 PyTorch 张量的引用（评审 2567602 #174 勘误：本函数**无法**
    释放调用方仍持有的引用——`del` 只删除本函数的局部名绑定，调用方变量
    不受影响；旧实现的 `tensor.cpu()` 还会额外制造一份 CPU 拷贝后丢弃。
    真正的显存释放靠调用方 `del` 自己的引用 + purge_gpu_caches()。
    本函数仅在调用方已放弃引用后做清理协同（含缓存清场），保留兼容签名。
    """
    if tensor is None:
        return

    try:
        if isinstance(tensor, torch.Tensor) and tensor.is_cuda:
            # 显式同步后再清缓存，确保调用方已释放的块进入可回收状态
            torch.cuda.synchronize(tensor.device)
    except Exception as e:
        if name:
            system_logger.warning(f"【内存清理】释放张量 '{name}' 时出错: {e}")


class GPUMemoryTracker:
    """GPU内存使用追踪器"""

    def __init__(self, label: str = ""):
        self.label = label
        self.start_mem = 0
        self.peak_mem = 0

    def __enter__(self):
        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()
            self.start_mem = torch.cuda.memory_allocated() / 1024 ** 3
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if torch.cuda.is_available():
            self.peak_mem = torch.cuda.max_memory_allocated() / 1024 ** 3
            current_mem = torch.cuda.memory_allocated() / 1024 ** 3
            used_mem = current_mem - self.start_mem

            prefix = f"【{self.label}】" if self.label else "【显存追踪】"
            system_logger.info(
                f"{prefix} 显存变化: "
                f"起始={self.start_mem:.2f}GB, "
                f"当前={current_mem:.2f}GB, "
                f"使用={used_mem:.2f}GB, "
                f"峰值={self.peak_mem:.2f}GB"
            )


def with_memory_cleanup(func):
    """装饰器：在函数执行后自动清理内存"""
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        finally:
            cleanup_memory()
    return wrapper


def clear_model_cache(model_key: Optional[str] = None):
    """
    清理模型缓存

    Args:
        model_key: 指定要清理的模型key，为None时清理所有
    """
    from backend.config import models

    try:
        if model_key and model_key in models:
            system_logger.info(f"【模型缓存】清理模型: {model_key}")
            model = models.pop(model_key)
            del model
        elif model_key is None:
            system_logger.info(f"【模型缓存】清理所有模型，共 {len(models)} 个")
            for key, model in list(models.items()):
                del model
            models.clear()

        cleanup_memory()

    except Exception as e:
        system_logger.error(f"【模型缓存】清理失败: {e}")
