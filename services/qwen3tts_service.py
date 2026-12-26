#!/usr/bin/env python3
"""
Qwen3-TTS 独立服务
从主进程本地引擎拆出，懒加载 + 动态选卡 + 空闲卸载
主 venv transformers 5.13 满足 >= 4.57 要求
启动方式: nohup python qwen3tts_service.py > logs/services/qwen3tts.log.stdout 2>&1 &

日志文件: logs/services/qwen3tts.log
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
import numpy as np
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

# Qwen3-TTS 源码路径（from qwen_tts import Qwen3TTSModel）
QWEN3TTS_SRC = os.path.join(PROJECT_ROOT, "algorithms", "Qwen3-TTS")
if QWEN3TTS_SRC not in sys.path:
    sys.path.insert(0, QWEN3TTS_SRC)

# ========== 日志配置（统一走 backend.logger_config）==========
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "qwen3tts_service",
    os.path.join(SERVICES_LOG_DIR, 'qwen3tts.log'),
)

# ========== 全局状态 ==========
# 三类型模型缓存：key = model_type（Base/CustomVoice/VoiceDesign）
models = {}
last_used_time = None
_gpu_id = None
_main_service_url = None
_load_lock = threading.Lock()

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))
NEEDED_MB = 3500  # VoiceDesign 峰值 ~3.5GB

# 默认参考音频（CustomVoice/VoiceDesign 不支持时回退 Base 模型使用）
DEFAULT_REF_AUDIO = "https://qianwen-res.oss-cn-beijing.aliyuncs.com/Qwen3-TTS-Repo/clone_1.wav"
DEFAULT_REF_TEXT = "甚至出现交易几乎停滞的情况。"


def _default_ref_audio() -> str:
    """离线环境的默认参考音频：优先用项目内说话人音频，避免远程下载（弱证书会失败）。"""
    try:
        import json as _json
        db_path = os.path.join(PROJECT_ROOT, "speakers", "speakers_db.json")
        with open(db_path, "r", encoding="utf-8") as f:
            db = _json.load(f)
        items = db.get("speakers", db) if isinstance(db, dict) else db
        if isinstance(items, dict):
            items = list(items.values())
        for spk in items:
            audio = spk.get("audio_path")
            if not audio:
                continue
            if not os.path.isabs(audio):
                audio = os.path.join(PROJECT_ROOT, audio)
            if os.path.exists(audio):
                logger.info(f"【默认参考】使用本地说话人音频: {audio}")
                return audio
    except Exception as e:
        logger.warning(f"【默认参考】本地说话人音频不可用，回退远程 URL: {e}")
    return DEFAULT_REF_AUDIO


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    global _gpu_id, _main_service_url

    logger.info("=" * 60)
    logger.info("【Qwen3-TTS服务】启动中...")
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


app = FastAPI(title="Qwen3-TTS 独立服务", lifespan=lifespan)

# 模型路径
MODELS_DIR = os.environ.get("MODELS_DIR", os.path.join(PROJECT_ROOT, "models"))
if not os.path.isabs(MODELS_DIR):
    MODELS_DIR = os.path.join(PROJECT_ROOT, MODELS_DIR)
MODEL_BASE_PATH = os.path.join(MODELS_DIR, "Qwen3-TTS", "Qwen")


def unload_model():
    """卸载模型，释放显存"""
    global models, last_used_time
    # 早退陷阱修复：模型为 None 也执行缓存清扫（僵尸缓存自愈）
    from backend.core.gpu_picker import purge_gpu_caches
    if not models:
        purge_gpu_caches()
        return
    # set_device 线程局部：卸载可能跑在非选卡线程，先对齐设备再清缓存
    from backend.core.gpu_picker import apply_picked_device
    apply_picked_device()
    logger.info("【模型卸载】正在卸载模型...")
    models.clear()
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
            json={"gpu_id": _gpu_id, "exclude_service": "qwen3tts", "needed_mb": needed_mb},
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


def load_model(model_type: str = "Base"):
    """加载 Qwen3-TTS 指定类型模型，带重试机制，OOM 时换卡重试再请求主服务驱逐"""
    global _gpu_id
    if model_type in models:
        _touch_last_used()
        return models[model_type]

    with _load_lock:
        if model_type in models:
            _touch_last_used()
            return models[model_type]

        # 延迟导入
        from qwen_tts import Qwen3TTSModel

        start_time = time.time()
        model_size = "1.7B"
        size_str = "1___7B"
        model_path = os.path.join(MODEL_BASE_PATH, f"Qwen3-TTS-12Hz-{size_str}-{model_type}")

        # 如果指定类型模型不存在，尝试加载 Base 模型
        if not os.path.exists(model_path):
            if model_type != "Base":
                logger.warning(f"【模型加载】{model_type} 模型不存在，尝试加载 Base 模型")
                model_path = os.path.join(MODEL_BASE_PATH, f"Qwen3-TTS-12Hz-{size_str}-Base")
            if not os.path.exists(model_path):
                raise FileNotFoundError(f"Qwen3-TTS 模型不存在: {model_path}")

        logger.info(f"【模型加载】路径: {model_path}")

        is_offline = os.environ.get('TRANSFORMERS_OFFLINE') == '1' or os.environ.get('HF_HUB_OFFLINE') == '1'
        attn_impl = "flash_attention_2" if torch.cuda.is_available() else "eager"

        # 尝试加载模型：每次重试前重新选卡，OOM 时再请求驱逐
        max_retries = 3
        failed_gpus = set()
        for attempt in range(max_retries):
            try:
                if IS_WORKER:
                    # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
                    # 进程内唯一可见卡即选中卡，不再自行选卡
                    _gpu_id = os.environ.get("GPU_ID", "0")
                else:
                    from backend.core.gpu_picker import ensure_gpu_for_load
                    new_gpu = ensure_gpu_for_load("qwen3tts", NEEDED_MB, exclude=failed_gpus)
                    if new_gpu is None:
                        raise RuntimeError(f"所有候选 GPU 显存不足（≥{NEEDED_MB}MB），无法加载模型")
                    _gpu_id = str(new_gpu)

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                    torch.cuda.synchronize()
                    logger.info(f"【模型加载】已清理GPU缓存，尝试 {attempt + 1}/{max_retries}")

                try:
                    models[model_type] = Qwen3TTSModel.from_pretrained(
                        model_path,
                        device_map="cuda",  # set_device 已切默认设备
                        torch_dtype=torch.bfloat16 if torch.cuda.is_available() else torch.float32,
                        attn_implementation=attn_impl,
                        local_files_only=is_offline,
                    )
                except TypeError:
                    # 旧版本 transformers 使用 dtype 参数
                    models[model_type] = Qwen3TTSModel.from_pretrained(
                        model_path,
                        device_map="cuda",
                        attn_implementation=attn_impl,
                        local_files_only=is_offline,
                    )
                _touch_last_used()

                duration = time.time() - start_time
                logger.info(f"【模型加载】完成 | 类型: {model_type} | GPU: {_gpu_id} | 耗时: {duration:.2f}s")
                return models[model_type]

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


def _load_base():
    """加载 Base 模型（回退场景用）"""
    return load_model("Base")


@app.get("/health")
async def health():
    """健康检查"""
    return {
        "status": "ok",
        "model_loaded": bool(models),
        "loaded_types": list(models.keys()),
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/model/load")
async def model_load(model_type: str = Form("Base")):
    """手动加载模型"""
    try:
        load_model(model_type)
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload():
    """手动卸载模型，释放显存"""
    if not models:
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
        "service_id": "qwen3tts",
        "model_loaded": bool(models),
        "loaded_types": list(models.keys()),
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
    speaker: Optional[str] = Form(None),
    instruct_text: Optional[str] = Form(None),
    voice_design_prompt: Optional[str] = Form(None),
    ref_audio_path: Optional[str] = Form(None),
    ref_text: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    x_vector_only_mode: Optional[str] = Form(None),
):
    """Qwen3-TTS 合成"""
    start_time = time.time()
    logger.info(f"【TTS请求】模式: {mode} | 文本: {text[:50]}...")

    try:
        # 模式 → 模型类型映射
        model_type_map = {
            "voice_clone": "VoiceClone",
            "custom_voice": "CustomVoice",
            "voice_design": "VoiceDesign",
            "base": "Base",
        }
        model_type = model_type_map.get(mode, "Base")
        tts = load_model(model_type)

        wav = None
        sr = 24000

        def _sync_infer():
            # set_device 是线程局部状态：工作线程默认设备是 cuda:0，
            # 必须先对齐到选卡线程选中的卡，否则新建张量落错卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            return _infer(tts, mode, text, speaker, instruct_text, voice_design_prompt,
                          ref_audio_path, ref_text, language, x_vector_only_mode)

        def _infer(_tts, _mode, _text, _speaker, _instruct, _design, _ref, _ref_text,
                   _language, _x_vector_only):
            nonlocal wav, sr
            # 受控参数归一化：language 形如 zh/en/auto（模型侧大小写不敏感，
            # "auto" 走自动检测）；x_vector_only_mode 是字符串 "true"/"false"
            _lang = (_language or "").strip()
            if _lang.lower() in ("", "zh", "chinese"):
                # 历史默认行为：克隆/设计走 Auto，custom_voice 走 Chinese
                _lang = None
            _xvec_only = str(_x_vector_only or "").strip().lower() in ("true", "1", "on")
            if _mode == "voice_clone":
                if not _ref or not os.path.exists(_ref):
                    raise HTTPException(status_code=400, detail=f"voice_clone 模式需要有效的参考音频路径: {_ref}")
                _x_vector_only_mode = _xvec_only if _x_vector_only else (not _ref_text)
                _wavs, sr = _tts.generate_voice_clone(
                    text=_text,
                    language=_lang or "Auto",
                    ref_audio=_ref,
                    ref_text=_ref_text or "",
                    x_vector_only_mode=_x_vector_only_mode,
                )
                wav = _wavs[0] if isinstance(_wavs, list) else _wavs

            elif _mode == "custom_voice":
                _spk = _speaker or "vivian"
                _success = False
                try:
                    if hasattr(_tts, 'generate_custom_voice'):
                        _wavs, sr = _tts.generate_custom_voice(
                            text=_text,
                            language=_lang or "Chinese",
                            speaker=_spk,
                            instruct=_instruct or "",
                            do_sample=True,
                            temperature=0.9,
                            top_k=50,
                            top_p=1.0,
                        )
                        wav = _wavs[0] if isinstance(_wavs, list) else _wavs
                        _success = True
                except (ValueError, NotImplementedError) as e:
                    if "does not support generate_custom_voice" in str(e) or "not implemented" in str(e).lower():
                        logger.warning(f"【TTS】CustomVoice不支持，回退到Base: {e}")
                    else:
                        raise

                if not _success:
                    tts_base = _load_base()
                    _wavs, sr = tts_base.generate_voice_clone(
                        text=_text,
                        language="Auto",
                        ref_audio=_default_ref_audio(),
                        ref_text=DEFAULT_REF_TEXT,
                        x_vector_only_mode=True,
                    )
                    wav = _wavs[0] if isinstance(_wavs, list) else _wavs

            elif _mode == "voice_design":
                if not _design:
                    raise HTTPException(status_code=400, detail="voice_design 模式需要 voice_design_prompt")
                _success = False
                try:
                    if hasattr(_tts, 'generate_voice_design'):
                        _wavs, sr = _tts.generate_voice_design(
                            text=_text,
                            language=_lang or "Auto",
                            instruct=_design,
                        )
                        wav = _wavs[0] if isinstance(_wavs, list) else _wavs
                        _success = True
                except ValueError as e:
                    if "does not support generate_voice_design" in str(e):
                        logger.warning(f"【TTS】VoiceDesign不支持，回退到Base: {e}")
                    else:
                        raise

                if not _success:
                    tts_base = _load_base()
                    _wavs, sr = tts_base.generate_voice_clone(
                        text=_text,
                        language="Auto",
                        ref_audio=_default_ref_audio(),
                        ref_text=DEFAULT_REF_TEXT,
                        x_vector_only_mode=True,
                    )
                    wav = _wavs[0] if isinstance(_wavs, list) else _wavs
            else:
                # base 模式：默认参考音频
                _wavs, sr = _tts.generate_voice_clone(
                    text=_text,
                    language="Auto",
                    ref_audio=_default_ref_audio(),
                    ref_text=DEFAULT_REF_TEXT,
                    x_vector_only_mode=True,
                )
                wav = _wavs[0] if isinstance(_wavs, list) else _wavs

        load_model(model_type)  # 确保加载（幂等）
        _touch_last_used()
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _sync_infer)

        if wav is None:
            raise HTTPException(status_code=500, detail="模型未返回音频数据")

        # 处理音频数据
        if isinstance(wav, list):
            audio_data = np.array(wav)
        else:
            audio_data = wav

        # 保存临时文件
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/qwen3tts_{timestamp}.wav"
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
        host = os.environ.get("QWEN3TTS_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【qwen3tts worker】启动 | {host}:{port}")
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
            service_name="qwen3tts",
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
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("QWEN3TTS_PORT", "8315"))
        host = os.environ.get("QWEN3TTS_HOST", "127.0.0.1")
        port = int(os.environ.get("QWEN3TTS_PORT", "8315"))
        logger.info(f"【qwen3tts supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
