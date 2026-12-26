#!/usr/bin/env python3
"""
VoxCPM 独立服务
从主进程本地引擎拆出，懒加载 + 动态选卡 + 空闲卸载
启动方式: nohup python voxcpm_service.py > logs/services/voxcpm.log.stdout 2>&1 &

日志文件: logs/services/voxcpm.log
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
import soundfile as sf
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

# VoxCPM 源码路径（from voxcpm import VoxCPM / voxcpm.model.voxcpm2）
VOXCPM_SRC = os.path.join(PROJECT_ROOT, "algorithms", "VoxCPM", "src")
if VOXCPM_SRC not in sys.path:
    sys.path.insert(0, VOXCPM_SRC)

# ========== 日志配置（统一走 backend.logger_config）==========
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "voxcpm_service",
    os.path.join(SERVICES_LOG_DIR, 'voxcpm.log'),
)

# ========== 全局状态 ==========
model = None
last_used_time = None
_gpu_id = None  # 当前服务使用的 GPU ID（每次加载模型时可能重新选卡）
_main_service_url = None
_load_lock = threading.Lock()  # 同进程内并发请求触发的加载串行化
# 推理互斥锁：VoxCPM2 的 StaticKVCache（current_length 计数器 + 静态 KV 张量）
# 是模型实例上的可变共享状态，并发生成会互相清缓存/交错推进槽位，
# 导致 stop head 失灵、槽位越过 8192 触发 device assert（CUDA context 报废）。
# 任务队列层并发=1 只保护队列路径，直连路由并发不受控，此处必须兜底。
_infer_lock = threading.Lock()

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))  # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))  # 心跳间隔秒
NEEDED_MB = 6000  # VoxCPM2 常驻 ~5.8GB


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    global _gpu_id, _main_service_url

    logger.info("=" * 60)
    logger.info("【VoxCPM服务】启动中...")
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


app = FastAPI(title="VoxCPM 独立服务", lifespan=lifespan)

# 模型路径：优先使用环境变量 MODELS_DIR，否则使用相对于脚本的路径
MODELS_DIR = os.environ.get("MODELS_DIR", os.path.join(PROJECT_ROOT, "models"))
if not os.path.isabs(MODELS_DIR):
    MODELS_DIR = os.path.join(PROJECT_ROOT, MODELS_DIR)
MODEL_PATH = os.path.join(MODELS_DIR, "VoxCPM", "VoxCPM2")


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
            json={"gpu_id": _gpu_id, "exclude_service": "voxcpm", "needed_mb": needed_mb},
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
    """加载 VoxCPM 模型，带重试机制，OOM 时换卡重试再请求主服务驱逐"""
    global model, _gpu_id
    if model is not None:
        _touch_last_used()
        return

    with _load_lock:
        if model is not None:
            _touch_last_used()
            return

        # 延迟导入
        from voxcpm import VoxCPM

        logger.info(f"【模型加载】路径: {MODEL_PATH}")
        start_time = time.time()

        # 离线模式
        is_offline = os.environ.get('TRANSFORMERS_OFFLINE') == '1' or os.environ.get('HF_HUB_OFFLINE') == '1'

        if not os.path.exists(MODEL_PATH):
            if is_offline:
                raise FileNotFoundError(f"离线模式下找不到本地模型: {MODEL_PATH}")
            MODEL_PATH_HF = "openbmb/VoxCPM2"
            logger.warning(f"【模型加载】本地模型不存在，尝试从HuggingFace加载: {MODEL_PATH_HF}")
        else:
            MODEL_PATH_HF = MODEL_PATH

        # 尝试加载模型：每次重试前重新选卡（外部进程可能占满原卡），OOM 时再请求驱逐
        max_retries = 3
        failed_gpus = set()
        for attempt in range(max_retries):
            try:
                # 每次尝试前重新选卡：懒加载时各卡空闲情况可能已变化
                if IS_WORKER:
                    # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
                    # 进程内唯一可见卡即选中卡，不再自行选卡
                    _gpu_id = os.environ.get("GPU_ID", "0")
                else:
                    from backend.core.gpu_picker import ensure_gpu_for_load
                    new_gpu = ensure_gpu_for_load("voxcpm", NEEDED_MB, exclude=failed_gpus)
                    if new_gpu is None:
                        raise RuntimeError(f"所有候选 GPU 显存不足（≥{NEEDED_MB}MB），无法加载模型")
                    _gpu_id = str(new_gpu)

                # 在加载前清理显存
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                    torch.cuda.synchronize()
                    logger.info(f"【模型加载】已清理GPU缓存，尝试 {attempt + 1}/{max_retries}")

                model = VoxCPM.from_pretrained(
                    MODEL_PATH_HF,
                    device="cuda",  # set_device 已切默认设备
                    load_denoiser=False,
                    local_files_only=is_offline,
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


def _is_v2():
    """检测模型是否为 VoxCPM2（影响克隆参数名）"""
    from voxcpm.model.voxcpm2 import VoxCPM2Model
    return isinstance(model.tts_model, VoxCPM2Model)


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
        "service_id": "voxcpm",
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
    mode: str = Form("base"),
    reference_wav_path: Optional[str] = Form(None),
    prompt_wav_path: Optional[str] = Form(None),
    prompt_text: Optional[str] = Form(None),
    control_prompt: Optional[str] = Form(None),
    voice_design_prompt: Optional[str] = Form(None),
    cfg_value: float = Form(2.0),
    inference_timesteps: int = Form(10),
):
    """VoxCPM TTS 合成"""
    start_time = time.time()
    logger.info(f"【TTS请求】模式: {mode} | 文本: {text[:50]}...")

    try:
        load_model()
        _touch_last_used()
        is_v2 = _is_v2()

        # 同步推理整体丢线程池，避免阻塞事件循环；推理本身经 _infer_lock 串行
        def _sync_infer():
            # set_device 是线程局部状态：工作线程默认设备是 cuda:0，
            # 必须先对齐到选卡线程选中的卡，否则新建张量落错卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()

            generate_kwargs = {
                "cfg_value": cfg_value,
                "inference_timesteps": inference_timesteps,
            }

            if mode == "voice_design" and voice_design_prompt:
                generate_kwargs["text"] = f"({voice_design_prompt}){text}"
            elif mode in ["clone", "ultimate_clone"] and reference_wav_path:
                generate_kwargs["text"] = text
                if control_prompt:
                    generate_kwargs["text"] = f"({control_prompt}){text}"
                # VoxCPM 克隆：reference_wav_path 提供音色（结构隔离 ref tokens）；
                # 参考文本配 prompt_wav_path + prompt_text（续写模式，告知参考音频
                # 内容以提升克隆质量）。注意 VoxCPM._generate 无 reference_text 参数。
                generate_kwargs["reference_wav_path"] = reference_wav_path
                if prompt_text:
                    generate_kwargs["prompt_wav_path"] = prompt_wav_path or reference_wav_path
                    generate_kwargs["prompt_text"] = prompt_text
            else:
                # base 模式
                generate_kwargs["text"] = text

            with _infer_lock:
                return model.generate(**generate_kwargs)

        loop = asyncio.get_running_loop()
        audio_data = await loop.run_in_executor(None, _sync_infer)

        if audio_data is None:
            raise HTTPException(status_code=500, detail="模型未返回音频数据")

        # 保存临时文件
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/voxcpm_{timestamp}.wav"
        sr = model.tts_model.sample_rate
        sf.write(output_path, audio_data, sr)

        duration = time.time() - start_time
        logger.info(f"【TTS完成】音频路径: {output_path} | 采样率: {sr} | 耗时: {duration:.2f}s")

        return {"success": True, "audio_path": output_path, "sample_rate": sr}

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
        host = os.environ.get("VOXCPM_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【voxcpm worker】启动 | {host}:{port}")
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
            service_name="voxcpm",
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
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("VOXCPM_PORT", "8313"))
        host = os.environ.get("VOXCPM_HOST", "127.0.0.1")
        port = int(os.environ.get("VOXCPM_PORT", "8313"))
        logger.info(f"【voxcpm supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
