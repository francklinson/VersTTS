#!/usr/bin/env python3
"""
OmniVoice 独立服务
使用 transformers 5.x，运行在独立端口上
启动方式: nohup python omnivoice_service.py > logs/services/omnivoice.log.stdout 2>&1 &
日志文件: logs/services/omnivoice.log
"""

import sys
import os

# 在导入任何模块之前，设置 transformers 5.x 路径
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

TRANSFORMERS5_PATH = os.path.join(PROJECT_ROOT, "lib", "transformers5")
sys.path.insert(0, TRANSFORMERS5_PATH)

import time
import traceback
import asyncio
import gc
import threading
import torch
import soundfile as sf
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from contextlib import asynccontextmanager
from typing import Optional
import logging

# ========== 日志配置（统一走 backend.logger_config）==========
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "omnivoice_service",
    os.path.join(SERVICES_LOG_DIR, 'omnivoice.log'),
)

# 添加 OmniVoice 算法路径
ALGORITHMS_PATH = os.path.join(PROJECT_ROOT, "algorithms", "OmniVoice")
if ALGORITHMS_PATH not in sys.path:
    sys.path.insert(0, ALGORITHMS_PATH)

from omnivoice import OmniVoice

# 全局模型
model = None
last_used_time = None
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：load_model() 是同步阻塞调用，若直接在 async handler 中执行会
# 阻塞事件循环，导致并发到达的 /health 健康检查超时（误报"服务未启动"）。
# 用线程锁串行化「加载+推理」临界区，并将整体放入 executor，事件循环不被阻塞。
_infer_lock = threading.Lock()

# 模型路径：优先使用环境变量 MODELS_DIR，否则使用相对于脚本的路径
# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv
MODELS_DIR = os.environ.get("MODELS_DIR", os.path.join(PROJECT_ROOT, "models"))
if not os.path.isabs(MODELS_DIR):
    MODELS_DIR = os.path.join(PROJECT_ROOT, MODELS_DIR)
MODEL_PATH = os.path.join(MODELS_DIR, "OmniVoice")

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))  # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))  # 心跳间隔秒


def unload_model():
    """卸载模型，释放显存。

    与推理互斥：在 _infer_lock 保护下卸载，避免空闲检查/手动卸载/主服务驱逐
    与正在进行的推理并发操作同一模型实例导致 CUDA 竞态。"""
    global model, last_used_time
    with _infer_lock:
        # 早退陷阱修复：模型为 None 也执行缓存清扫——推理 OOM 后张量可能
        # 已被异常路径清空，但缓存块仍钉在卡上，直接 return 会漏清理。
        from backend.core.gpu_picker import purge_gpu_caches
        if model is None:
            purge_gpu_caches()
            return
        print("【OmniVoice服务】正在卸载模型...")
        model = None
        last_used_time = None
        purge_gpu_caches()
        print("【OmniVoice服务】GPU缓存已清理")


def _touch_last_used():
    """更新最后使用时间"""
    global last_used_time
    last_used_time = time.time()


def _request_eviction_from_main_service(needed_mb: int):
    """OOM 时请求主服务驱逐同 GPU 上其他模型"""
    try:
        import requests
        print(f"【OmniVoice服务】请求主服务释放 {needed_mb}MB 显存 (GPU: {_gpu_id})")
        resp = requests.post(
            f"{_main_service_url}/services/evict",
            json={"gpu_id": _gpu_id, "exclude_service": "omnivoice", "needed_mb": needed_mb},
            timeout=30,
            verify=False,
        )
        if resp.status_code == 200:
            result = resp.json()
            evicted = result.get("evicted_services", [])
            print(f"【OmniVoice服务】主服务已驱逐: {evicted}")
            return True
        else:
            print(f"【OmniVoice服务】主服务返回: {resp.status_code}")
            return False
    except Exception as e:
        print(f"【OmniVoice服务】OOM驱逐请求失败: {e}")
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    global _gpu_id, _main_service_url

    # 获取 GPU ID
    _gpu_id = os.environ.get("GPU_ID", "0")
    # 主服务地址
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    # app 仅在 worker 模式下运行（supervisor 模式跑 supervisor_app，见文件尾）。
    # 注册/心跳/空闲卸载全由 supervisor 负责：进程被杀即卸载；也不向主服务
    # 注册，否则与 supervisor 心跳撞同一 service_id，字段互相覆盖。
    yield
    unload_model()

    print("【OmniVoice服务】已停止")


app = FastAPI(title="OmniVoice 独立服务", lifespan=lifespan)


def load_model():
    """加载 OmniVoice 模型，带重试机制，OOM 时换卡重试再请求主服务驱逐"""
    global model, _gpu_id
    if model is not None:
        _touch_last_used()
        return

    print(f"【OmniVoice服务】正在加载模型: {MODEL_PATH}")
    is_offline = os.environ.get('TRANSFORMERS_OFFLINE') == '1'

    # 尝试加载模型：每次重试前重新选卡（外部进程可能占满原卡），OOM 时再请求驱逐
    max_retries = 3
    failed_gpus = set()
    for attempt in range(max_retries):
        try:
            # 每次尝试前重新选卡
            if IS_WORKER:
                # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
                # 进程内唯一可见卡即选中卡，不再自行选卡
                _gpu_id = os.environ.get("GPU_ID", "0")
            else:
                from backend.core.gpu_picker import ensure_gpu_for_load
                new_gpu = ensure_gpu_for_load("omnivoice", 3000, exclude=failed_gpus)
                if new_gpu is None:
                    raise RuntimeError("所有候选 GPU 显存不足（≥3000MB），无法加载模型")
                _gpu_id = str(new_gpu)

            # 在加载前清理显存
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                torch.cuda.synchronize()
                print(f"【OmniVoice服务】已清理GPU缓存，尝试 {attempt + 1}/{max_retries}")

            model = OmniVoice.from_pretrained(
                MODEL_PATH,
                device_map="cuda:0" if torch.cuda.is_available() else "cpu",
                dtype=torch.float16 if torch.cuda.is_available() else torch.float32,
                local_files_only=is_offline
            )
            _touch_last_used()
            print(f"【OmniVoice服务】模型加载完成 | GPU: {_gpu_id}")
            return

        except RuntimeError as e:
            failed_gpus.add(int(_gpu_id))
            if ("CUDA" in str(e) or "out of memory" in str(e).lower()) and attempt < max_retries - 1:
                print(f"【OmniVoice服务】GPU OOM，尝试驱逐其他模型后换卡重试... ({attempt + 1}/{max_retries})")
                _request_eviction_from_main_service(needed_mb=4000)
                time.sleep(3)
            else:
                raise

    raise RuntimeError(f"模型加载失败，已重试 {max_retries} 次")


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model_loaded": model is not None,
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/tts")
async def tts(
    text: str = Form(...),
    mode: str = Form("auto_voice"),
    ref_audio: Optional[str] = Form(None),
    ref_text: Optional[str] = Form(None),
    voice_design_prompt: Optional[str] = Form(None),
    num_steps: int = Form(32),
    speed: float = Form(1.0)
):
    """OmniVoice TTS 合成"""
    import time as _time
    _t0 = _time.time()

    try:
        logger.info(f"【OmniVoice TTS请求】模式: {mode}, 文本: {text[:50]}..., 步数: {num_steps}, 语速: {speed}")

        kwargs = {"text": text, "num_step": num_steps, "speed": speed}

        if mode == "voice_clone" and ref_audio:
            kwargs["ref_audio"] = ref_audio
            if ref_text:
                kwargs["ref_text"] = ref_text
            logger.info(f"【声音克隆】参考音频: {ref_audio}, 参考文本: {ref_text}")
        elif mode == "voice_design" and voice_design_prompt:
            kwargs["instruct"] = voice_design_prompt
            logger.info(f"【声音设计】提示: {voice_design_prompt}")
        else:
            logger.info(f"【自动音色】模式")

        logger.info(f"【生成参数】{kwargs}")

        # load_model() 是同步阻塞调用（首次/重载耗时数秒），若直接在 async handler
        # 中执行会阻塞事件循环，导致并发到达的 /health 健康检查 3s 超时，被主服务
        # 误判为"服务未启动"。将「加载+推理」整体放入线程池执行，事件循环保持畅通；
        # _infer_lock 串行化临界区，避免并发加载与并发推理冲突（同一模型实例非线程安全）。
        loop = asyncio.get_running_loop()

        def _load_and_generate():
            # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            with _infer_lock:
                _lt0 = _time.time()
                load_model()
                _load_dur_local = _time.time() - _lt0
                _touch_last_used()
                _gt0 = _time.time()
                _result = model.generate(**kwargs)
                _gen_dur_local = _time.time() - _gt0
                return _result, _load_dur_local, _gen_dur_local

        audio_list, _load_dur, _gen_dur = await loop.run_in_executor(None, _load_and_generate)
        _t_gen_end = _time.time()
        audio_data = audio_list[0] if isinstance(audio_list, list) else audio_list

        logger.info(f"【音频生成】数据类型: {type(audio_data)}, 形状: {audio_data.shape if hasattr(audio_data, 'shape') else 'N/A'}")

        # 保存临时文件
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/omnivoice_{timestamp}.wav"
        sf.write(output_path, audio_data, samplerate=24000)
        _t_save_end = _time.time()

        logger.info(
            f"【音频保存】路径: {output_path} | 耗时分解: 加载={_load_dur:.2f}s 推理={_gen_dur:.2f}s "
            f"保存={(_t_save_end - _t_gen_end):.2f}s 总={(_t_save_end - _t0):.2f}s"
        )

        # 返回音频文件路径
        return {"success": True, "audio_path": output_path, "sample_rate": 24000}

    except ValueError as e:
        error_msg = str(e)
        if "Conflicting instruct" in error_msg:
            logger.error(f"【OmniVoice TTS错误】音色描述参数冲突: {error_msg}")
            raise HTTPException(
                status_code=400,
                detail=f"音色描述参数冲突：每个类别（性别、年龄、音调、风格、口音、方言）只能指定一个值。例如：'男，儿童，低音调'，不要在同一类别中指定多个值。"
            )
        else:
            logger.error(f"【OmniVoice TTS错误】参数错误: {error_msg}")
            logger.error(f"【错误堆栈】\n{traceback.format_exc()}")
            raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"【OmniVoice TTS错误】异常类型: {type(e).__name__}, 错误信息: {str(e)}")
        logger.error(f"【错误堆栈】\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {str(e)}")


@app.post("/model/load")
async def model_load():
    """手动加载模型"""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: load_model())
    return {"success": True}


@app.post("/model/unload")
async def model_unload():
    """手动卸载模型，释放显存"""
    if model is None:
        return {"success": True, "message": "模型未加载"}
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: unload_model())
    return {"success": True, "message": "模型已卸载"}


@app.get("/model/status")
async def model_status():
    """获取模型状态"""
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    idle_seconds = time.time() - last_used_time if last_used_time else None
    return {
        "service_id": "omnivoice",
        "model_loaded": model is not None,
        "vram_used_mb": vram_mb,
        "last_used_time": last_used_time,
        "idle_seconds": int(idle_seconds) if idle_seconds is not None else None,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        host = os.environ.get("OMNIVOICE_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【omnivoice worker】启动 | {host}:{port}")
        uvicorn.run(app, host=host, port=port)
    else:
        # ============================================================================
        # 子进程隔离改造（fcosyvoice 模式）：
        #   默认入口 = supervisor（对外端口不变，不碰 CUDA，~0 显存），
        #              懒加载时选卡 + spawn worker（动态端口），
        #              空闲超时杀 worker——CUDA 上下文随进程彻底归零。
        # ============================================================================
        from backend.core.service_supervisor import WorkerProc, build_supervisor_app

        worker = WorkerProc(
            service_name="omnivoice",
            script_path=os.path.abspath(__file__),
            needed_mb=3000,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/tts"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("OMNIVOICE_PORT", "8300"))
        host = os.environ.get("OMNIVOICE_HOST", "127.0.0.1")
        port = int(os.environ.get("OMNIVOICE_PORT", "8300"))
        logger.info(f"【omnivoice supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
