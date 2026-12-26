#!/usr/bin/env python3
"""
IndexTTS 独立服务
从主进程本地引擎拆出，懒加载 + 动态选卡 + 空闲卸载
启动方式: nohup python indextts_service.py > logs/services/indextts.log.stdout 2>&1 &

日志文件: logs/services/indextts.log
"""

import sys
import os
import time
import traceback
import asyncio
import threading

# torch.compile 缓存目录：/tmp/torchinductor_<user> 可能被 root 占用导致 PermissionError，
# 统一指向项目内可写目录（必须在 import torch 之前设置）
os.environ.setdefault("TORCHINDUCTOR_CACHE_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "models", "torch_cache", "inductor"))
os.environ.setdefault("TRITON_CACHE_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "models", "torch_cache", "triton"))

import torch
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from contextlib import asynccontextmanager
from typing import Optional

# ========== 项目路径 ==========
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv

# IndexTTS 源码路径
INDEXTTS_SRC = os.path.join(PROJECT_ROOT, "algorithms", "IndexTTS")
if INDEXTTS_SRC not in sys.path:
    sys.path.insert(0, INDEXTTS_SRC)

# IndexTTS 依赖（modelscope/sentencepiece/json5/munch/textstat 等）
# 若未装入 .venv，则从项目内 lib/indextts_deps 与 lib/fishspeech_deps 加载
_lib_dir = os.path.join(PROJECT_ROOT, "lib")
for _dep in ('indextts_deps', 'fishspeech_deps'):
    _dep_dir = os.path.join(_lib_dir, _dep)
    if os.path.isdir(_dep_dir) and _dep_dir not in sys.path:
        sys.path.append(_dep_dir)

# ========== 日志配置（统一走 backend.logger_config）==========
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "indextts_service",
    os.path.join(SERVICES_LOG_DIR, 'indextts.log'),
)

# ========== 全局状态 ==========
model = None
last_used_time = None
_gpu_id = None
_main_service_url = None
_load_lock = threading.Lock()

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))
NEEDED_MB = 3000


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    global _gpu_id, _main_service_url

    logger.info("=" * 60)
    logger.info("【IndexTTS服务】启动中...")
    logger.info(f"【空闲超时】{IDLE_TIMEOUT}s | 【心跳间隔】{HEARTBEAT_INTERVAL}s")
    logger.info("=" * 60)

    _gpu_id = os.environ.get("GPU_ID", "0")
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    # app 仅在 worker 模式下运行（supervisor 模式跑 supervisor_app，见文件尾）。
    # 注册/心跳/空闲卸载全由 supervisor 负责：进程被杀即卸载；也不向主服务
    # 注册，否则与 supervisor 心跳撞同一 service_id，字段互相覆盖。
    yield
    unload_model()


app = FastAPI(title="IndexTTS 独立服务", lifespan=lifespan)

# 模型路径
MODELS_DIR = os.environ.get("MODELS_DIR", os.path.join(PROJECT_ROOT, "models"))
if not os.path.isabs(MODELS_DIR):
    MODELS_DIR = os.path.join(PROJECT_ROOT, MODELS_DIR)
MODEL_DIR = os.path.join(MODELS_DIR, "IndexTTS")


def unload_model():
    """卸载模型，释放显存"""
    global model, last_used_time
    # 早退陷阱修复：模型为 None 也执行缓存清扫（僵尸缓存自愈）
    from backend.core.gpu_picker import purge_gpu_caches
    if model is None:
        purge_gpu_caches()
        return
    # set_device 线程局部：卸载可能跑在非选卡线程，先对齐设备再清缓存
    from backend.core.gpu_picker import apply_picked_device
    apply_picked_device()
    logger.info("【模型卸载】正在卸载模型...")
    model = None
    last_used_time = None
    from backend.core.gpu_picker import purge_gpu_caches
    purge_gpu_caches()


def _touch_last_used():
    """更新最后使用时间"""
    global last_used_time
    last_used_time = time.time()


def _request_eviction_from_main_service(needed_mb: int):
    """OOM 时请求主服务驱逐同 GPU 上其他模型"""
    try:
        import requests
        logger.info(f"【OOM驱逐】请求主服务释放 {needed_mb}MB 显存 (GPU: {_gpu_id})")
        resp = requests.post(
            f"{_main_service_url}/services/evict",
            json={"gpu_id": _gpu_id, "exclude_service": "indextts", "needed_mb": needed_mb},
            timeout=30,
            verify=False,
        )
        if resp.status_code == 200:
            result = resp.json()
            evicted = result.get("evicted_services", [])
            logger.info(f"【OOM驱逐】主服务已驱逐: {evicted}")
            return True
        else:
            logger.warning(f"【OOM驱逐】主服务返回: {resp.status_code}")
            return False
    except Exception as e:
        logger.warning(f"【OOM驱逐】请求失败: {e}")
        return False


def load_model():
    """加载 IndexTTS2 模型，带重试机制，OOM 时换卡重试再请求主服务驱逐"""
    global model, _gpu_id
    if model is not None:
        _touch_last_used()
        return

    with _load_lock:
        if model is not None:
            _touch_last_used()
            return

        # 延迟导入
        from indextts.infer_v2 import IndexTTS2

        start_time = time.time()
        cfg_path = os.path.join(MODEL_DIR, "config.yaml")
        logger.info(f"【模型加载】路径: {MODEL_DIR}")

        # 尝试加载模型：每次重试前重新选卡，OOM 时再请求驱逐
        max_retries = 3
        failed_gpus = set()
        for attempt in range(max_retries):
            try:
                if IS_WORKER:
                    # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
                    # 进程内唯一可见卡即选中卡，不再自行选卡
                    _gpu_id = os.environ.get("GPU_ID", "0")
                    # worker 单卡可见，本地索引恒为 0
                    new_gpu = 0
                else:
                    from backend.core.gpu_picker import ensure_gpu_for_load
                    new_gpu = ensure_gpu_for_load("indextts", NEEDED_MB, exclude=failed_gpus)
                    if new_gpu is None:
                        raise RuntimeError(f"所有候选 GPU 显存不足（≥{NEEDED_MB}MB），无法加载模型")
                    _gpu_id = str(new_gpu)

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                    torch.cuda.synchronize()
                    logger.info(f"【模型加载】已清理GPU缓存，尝试 {attempt + 1}/{max_retries}")

                # 按照GitHub示例初始化: use_fp16=False, use_cuda_kernel=False, use_deepspeed=False
                # IndexTTS2 内部 torch.cuda.set_device(device) 要求带索引号，"cuda" 会被拒绝
                model = IndexTTS2(
                    cfg_path=cfg_path,
                    model_dir=MODEL_DIR,
                    use_fp16=False,
                    device=f"cuda:{new_gpu}",
                    use_cuda_kernel=False,
                    use_deepspeed=False,
                )
                _touch_last_used()

                duration = time.time() - start_time
                logger.info(f"【模型加载】完成 | GPU: {_gpu_id} | 耗时: {duration:.2f}s")
                return

            except RuntimeError as e:
                failed_gpus.add(int(_gpu_id) if _gpu_id is not None else 0)
                if ("CUDA" in str(e) or "out of memory" in str(e).lower()) and attempt < max_retries - 1:
                    logger.warning(f"【模型加载】GPU OOM，尝试驱逐其他模型后换卡重试... ({attempt + 1}/{max_retries})")
                    _request_eviction_from_main_service(needed_mb=NEEDED_MB)
                    time.sleep(3)
                else:
                    logger.error(f"【模型加载】失败: {str(e)}")
                    raise

        raise RuntimeError(f"模型加载失败，已重试 {max_retries} 次")


@app.get("/health")
async def health():
    """健康检查"""
    return {
        "status": "ok",
        "model_loaded": model is not None,
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/model/load")
async def model_load():
    """手动加载模型"""
    try:
        load_model()
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload():
    """手动卸载模型，释放显存"""
    if model is None:
        return {"success": True, "message": "模型未加载"}
    unload_model()
    return {"success": True, "message": "模型已卸载"}


@app.get("/model/status")
async def model_status():
    """获取模型状态"""
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    idle_seconds = time.time() - last_used_time if last_used_time else None
    return {
        "service_id": "indextts",
        "model_loaded": model is not None,
        "vram_used_mb": vram_mb,
        "last_used_time": last_used_time,
        "idle_seconds": int(idle_seconds) if idle_seconds is not None else None,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/tts")
async def tts(
    text: str = Form(...),
    spk_audio_prompt: str = Form(...),
    emotion_text: Optional[str] = Form(None),
    temperature: float = Form(0.8),
    top_p: float = Form(0.8),
    top_k: int = Form(30),
    emo_alpha: float = Form(0.6),
):
    """IndexTTS 合成"""
    start_time = time.time()
    logger.info(f"【TTS请求】文本: {text[:50]}...")

    try:
        if not spk_audio_prompt or not os.path.exists(spk_audio_prompt):
            raise HTTPException(status_code=400, detail=f"参考音频不存在: {spk_audio_prompt}")

        load_model()
        _touch_last_used()

        # 保存临时文件
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/indextts_{timestamp}.wav"

        # infer 参数（按主服务原样平移）
        infer_kwargs = {
            "spk_audio_prompt": spk_audio_prompt,
            "text": text,
            "output_path": output_path,
            "verbose": True,
            # 采样参数透传
            "temperature": temperature,
            "top_p": top_p,
            "top_k": top_k if top_k > 0 else None,
        }

        # 情感描述支持
        if emotion_text and emotion_text.strip():
            infer_kwargs["use_emo_text"] = True
            infer_kwargs["emo_text"] = emotion_text.strip()
            infer_kwargs["emo_alpha"] = emo_alpha

        def _sync_infer():
            # set_device 是线程局部状态：工作线程默认设备是 cuda:0，
            # 必须先对齐到选卡线程选中的卡，否则新建张量落错卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            model.infer(**infer_kwargs)

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _sync_infer)

        if not os.path.exists(output_path):
            raise HTTPException(status_code=500, detail="模型未生成音频文件")

        duration = time.time() - start_time
        logger.info(f"【TTS完成】音频路径: {output_path} | 耗时: {duration:.2f}s")

        return {"success": True, "audio_path": output_path, "sample_rate": 24000}

    except HTTPException:
        raise
    except Exception as e:
        duration = time.time() - start_time
        logger.error(f"【TTS错误】异常类型: {type(e).__name__} | 错误: {str(e)} | 耗时: {duration:.2f}s")
        logger.error(f"【错误堆栈】\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {str(e)}")


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        host = os.environ.get("INDEXTTS_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【indextts worker】启动 | {host}:{port}")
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
            service_name="indextts",
            script_path=os.path.abspath(__file__),
            needed_mb=NEEDED_MB,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/tts"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("INDEXTTS_PORT", "8316"))
        host = os.environ.get("INDEXTTS_HOST", "127.0.0.1")
        port = int(os.environ.get("INDEXTTS_PORT", "8316"))
        logger.info(f"【indextts supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
