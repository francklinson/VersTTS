#!/usr/bin/env python3
"""
dots.tts 模型加载器
"""

import os
import sys
import time

import torch
from fastapi import HTTPException

from backend.logger_config import OperationLogger, system_logger
from backend.config import models, ALGORITHM_PATHS, MODEL_PATHS, MODELS_DIR, ALGORITHMS_DIR
from backend.core.model_manager import model_manager
from backend.core.gpu_allocator import get_engine_local_index, get_engine_physical_gpu, load_lock


def get_dotstts_model():
    """获取或加载dots.tts模型"""
    key = "dotstts"
    display_name = "dots.tts"
    estimated_vram_mb = 8000  # 约8GB显存

    if key not in models:
        start_time = time.time()
        OperationLogger.log_model_load(display_name, "开始加载")

        # 添加 dots.tts 源码路径
        dotstts_src = ALGORITHM_PATHS.get('dotstts_src') or os.path.join(ALGORITHMS_DIR, 'dotstts', 'src')
        if dotstts_src not in sys.path:
            sys.path.insert(0, dotstts_src)

        # dots.tts 部分依赖（torchdiffeq/langcodes/lingua-language-detector/WeTextProcessing）
        # 若未装入 .venv，则从项目内 lib/dotstts_deps 加载
        dotstts_deps = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'lib', 'dotstts_deps')
        if os.path.isdir(dotstts_deps) and dotstts_deps not in sys.path:
            sys.path.append(dotstts_deps)

        from dots_tts.runtime import DotsTtsRuntime

        # 确定模型权重路径
        model_path = os.environ.get("DOTSTTS_PATH")
        if not model_path:
            model_path = MODEL_PATHS.get('dotstts')
        if not model_path:
            model_path = os.path.join(MODELS_DIR, 'dotstts')

        # 检查是否离线模式
        is_offline = os.environ.get('TRANSFORMERS_OFFLINE') == '1' or os.environ.get('HF_HUB_OFFLINE') == '1'

        if not os.path.exists(model_path):
            if is_offline:
                raise FileNotFoundError(f"离线模式下找不到本地模型: {model_path}")
            system_logger.warning(f"【模型加载】本地模型不存在，尝试从HuggingFace加载: {model_path}")

        system_logger.info(f"【模型加载】dots.tts 模型路径: {model_path}")

        # 多卡分配：dotstts 内部用 torch.device("cuda")（默认设备），
        # 需通过 set_device 指定卡。set_device 是进程级全局状态，
        # 并发加载会串台，故用 load_lock 串行化。
        local_gpu = get_engine_local_index(key)
        physical_gpu = get_engine_physical_gpu(key)
        system_logger.info(f"【模型加载】{display_name} 使用设备 cuda:{local_gpu}（物理卡 {physical_gpu}）")

        # OOM 驱逐重试
        oom_retried = False
        while True:
            try:
                with load_lock():
                    if torch.cuda.is_available():
                        torch.cuda.set_device(local_gpu)
                    models[key] = DotsTtsRuntime.from_pretrained(
                        model_path,
                        precision="bfloat16",
                        optimize=False,
                        max_generate_length=500,
                    )
                break  # 加载成功，跳出循环
            except RuntimeError as e:
                if ("CUDA" in str(e) or "out of memory" in str(e).lower()) and not oom_retried:
                    system_logger.warning(f"【模型加载】{display_name} OOM，尝试驱逐其他模型...")
                    model_manager.request_eviction(needed_mb=estimated_vram_mb, exclude_key=key)
                    time.sleep(3)
                    models.pop(key, None)
                    oom_retried = True
                else:
                    raise
            except Exception as e:
                OperationLogger.log_model_load(display_name, "失败", 0, str(e))
                system_logger.error(f"【模型加载】dots.tts 失败: {e}")
                raise HTTPException(status_code=500, detail=f"dots.tts模型加载失败: {str(e)}")

        model_manager.touch(key)  # 加载后更新使用时间

        duration = time.time() - start_time
        gpu_mem = torch.cuda.memory_allocated() / 1024 ** 3 if torch.cuda.is_available() else 0
        OperationLogger.log_model_load(display_name, "成功", duration, f"GPU内存: {gpu_mem:.2f}GB")
        OperationLogger.log_performance(f"{display_name}加载", duration, 0, gpu_mem)

    model_manager.touch(key)  # 每次获取都更新使用时间
    return models[key]
