#!/usr/bin/env python3
"""Vevo 音声转换独立微服务（端口 8308）。

Amphion Vevo-Timbre 模式：源音频保风格（韵律/语速/情感），音色换成目标参考。
零样本（无需训练），与 Seed-VC / MeanVC 同场景但模型更大、效果更强（Emilia 101k 小时训练）。

推理链路：
  源音频 24k → 重采样 16k → HuBERT-Large layer-18 特征（用 Amphion 官方 mean/std 归一化）
  → VQ tokenizer（vq8192, 177MB）得到内容 token
  目标参考同样得到音色 token，两者拼接 [ref_codes, src_codes]
  → Flow Matching Transformer（1.35GB, flow_matching_steps=32）反扩散出 mel
  → Vocos 声码器（1.02GB）→ 24kHz 波形

模型文件（本地，离线加载）：
  models/voice_conversion/models/amphion--Vevo/
    tokenizer/vq8192/model.safetensors          内容-风格 VQ tokenizer
    acoustic_modeling/Vq8192ToMels/model.safetensors  FMT 主模型
    acoustic_modeling/Vocoder/model.safetensors       Vocos 声码器生成器
    Vq8192ToMels.json / Vocoder.json            Amphion 结构 config（json5）
    hubert_large_l18_mean_std.npz               HuBERT layer-18 归一化统计
  models/voice_conversion/models/hubert/hubert_large_l18_torchaudio.pth
    HuBERT-Large（torchaudio 格式；原 fairseq 权重经键名转换而来，
    因 download.pytorch.org 不可达；layer-18 特征已数值验证与官方统计对齐）

依赖离线化：
  Amphion 源码子集 vendor 到 archive/extracted/Amphion（仅推理模块，无训练器）；
  json5 解包到 lib/vevo_deps；IPython 用 stub 替代（vevo_utils 仅演示用）。
"""

import os
import sys
import gc
import time
import types
import math
import threading
import asyncio
from contextlib import asynccontextmanager

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv
os.chdir(PROJECT_ROOT)

# ---------- 离线依赖路径 ----------
_AMPHION_SRC = os.path.join(PROJECT_ROOT, "archive", "extracted", "Amphion")
_VEVO_DEPS = os.path.join(PROJECT_ROOT, "lib", "vevo_deps")

# IPython stub：vevo_utils 顶部 import IPython.display（notebook 演示用），服务环境无 IPython
if "IPython" not in sys.modules:
    _ipy = types.ModuleType("IPython")
    _ipy_display = types.ModuleType("IPython.display")

    class _Noop:
        def __init__(self, *a, **k):
            pass

    _ipy_display.display = lambda *a, **k: None
    _ipy_display.Audio = _Noop
    _ipy.display = _ipy_display
    sys.modules["IPython"] = _ipy
    sys.modules["IPython.display"] = _ipy_display

from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR  # noqa: E402

# Amphion 路径必须在 backend 之后插到 sys.path 最前——backend.logger_config 会把
# algorithms/GPT-SoVITS/GPT_SoVITS 加进 sys.path，其中的 utils.py 会遮蔽 Amphion 的
# utils 包，导致 `from utils.util import load_config` 解析到错误模块
for _p in (_AMPHION_SRC, _VEVO_DEPS):
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)

SERVICE_NAME = "vevo_service"
logger = setup_service_logger(
    SERVICE_NAME,
    os.path.join(SERVICES_LOG_DIR, 'vevo.log'),
)

import torch  # noqa: E402
import torchaudio  # noqa: E402
import numpy as np  # noqa: E402
import yaml  # noqa: E402
import safetensors.torch  # noqa: E402
import accelerate  # noqa: E402
import librosa  # noqa: E402
from fastapi import FastAPI, Form, HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

# Amphion 模块（依赖上述 sys.path 与 stub，必须后置 import）
from models.vc.vevo.vevo_utils import (  # noqa: E402
    VevoInferencePipeline,
    build_fmt_model,
    build_mel_model,
    build_vocoder_model,
    load_checkpoint,
)
from models.codec.kmeans.repcodec_model import RepCodec  # noqa: E402
from torchaudio.pipelines import HUBERT_LARGE  # noqa: E402
from torchaudio.pipelines._wav2vec2 import utils as _bundle_utils  # noqa: E402

# ---------- 模型路径 ----------
_VC_MODELS_DIR = os.path.join(PROJECT_ROOT, "models", "voice_conversion", "models")
VEVO_DIR = os.path.join(_VC_MODELS_DIR, "amphion--Vevo")
FMT_CFG = os.path.join(VEVO_DIR, "Vq8192ToMels.json")
FMT_CKPT_DIR = os.path.join(VEVO_DIR, "acoustic_modeling", "Vq8192ToMels")
VOCODER_CFG = os.path.join(VEVO_DIR, "Vocoder.json")
VOCODER_CKPT_DIR = os.path.join(VEVO_DIR, "acoustic_modeling", "Vocoder")
TOKENIZER_CKPT = os.path.join(VEVO_DIR, "tokenizer", "vq8192", "model.safetensors")
HUBERT_STAT_NPZ = os.path.join(VEVO_DIR, "hubert_large_l18_mean_std.npz")
HUBERT_CKPT = os.path.join(_VC_MODELS_DIR, "hubert", "hubert_large_l18_torchaudio.pth")

OUTPUT_SR = 24000   # Vevo 输出 24kHz
# Flow matching 反扩散步数：上游默认 32；质量/速度可调参数
DEFAULT_FM_STEPS = 32
MIN_FM_STEPS, MAX_FM_STEPS = 4, 64

# 全局模型容器（懒加载）
_models = None  # dict: pipeline, device
last_used_time = None
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：避免并发推理显存溢出，且懒加载阻塞时不拖死 /health
_infer_lock = threading.Lock()

# ---------- 空闲超时配置 ----------
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))    # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))


def _check_model_files():
    """启动期检查权重文件齐备，缺失即拒绝启动（避免运行期才发现不可用）。"""
    required = [
        ("VQ tokenizer", TOKENIZER_CKPT),
        ("HuBERT 统计 npz", HUBERT_STAT_NPZ),
        ("HuBERT-Large 权重", HUBERT_CKPT),
        ("FMT config", FMT_CFG),
        ("FMT 权重", os.path.join(FMT_CKPT_DIR, "model.safetensors")),
        ("Vocoder config", VOCODER_CFG),
        ("Vocoder 权重", os.path.join(VOCODER_CKPT_DIR, "model.safetensors")),
    ]
    missing = [(n, p) for n, p in required if not os.path.isfile(p)]
    if missing:
        for n, p in missing:
            logger.error(f"【Vevo服务】缺失模型文件: {n} -> {p}")
        raise FileNotFoundError(f"Vevo 模型文件缺失: {[n for n, _ in missing]}")
    logger.info("【Vevo服务】模型文件检查通过")


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


def _load_hubert_local(device):
    """离线构建 HUBERT_LARGE bundle 模型（Amphion 原版 bundle.get_model() 要在线下载）。

    权重由 facebook/hubert-large-ll60k 的 HF transformers 格式转换而来，
    键名映射见 models/voice_conversion/models/amphion--Vevo/DOWNLOADED_FILES.md。
    """
    model = _bundle_utils._get_model(HUBERT_LARGE._model_type, HUBERT_LARGE._params)
    sd = torch.load(HUBERT_CKPT, map_location="cpu", weights_only=True)
    model.load_state_dict(sd)   # strict：转换时已验证 missing/unexpected 均为 0
    model = _bundle_utils._extend_model(model, normalize_waveform=True)
    model.eval()
    model.to(device)
    return model


def load_model():
    """加载 Vevo-Timbre 全链路（HuBERT + VQ tokenizer + FMT + Vocos）。权重本地，不依赖网络。

    加载前动态选卡：外部进程可能占满启动时分配的原卡。
    """
    global _models, _gpu_id
    if _models is not None:
        _touch_last_used()
        return

    from utils.util import load_config  # Amphion 的 config 解析（json5，返回属性访问的 JsonHParams）

    # 动态选卡（懒加载时各卡空闲情况可能已变化）
    if IS_WORKER:
        # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
        # 进程内唯一可见卡即选中卡，不再自行选卡
        _gpu_id = os.environ.get("GPU_ID", "0")
    else:
        from backend.core.gpu_picker import ensure_gpu_for_load
        new_gpu = ensure_gpu_for_load("vevo", 4500)
        if new_gpu is None:
            raise RuntimeError("所有候选 GPU 显存不足（≥4500MB），无法加载模型")
        _gpu_id = str(new_gpu)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    logger.info("【Vevo服务】正在加载模型...")
    _t0 = time.time()

    fmt_cfg = load_config(FMT_CFG)
    vocoder_cfg = load_config(VOCODER_CFG)
    # config 里是 Amphion 仓库相对路径，换成绝对路径
    stat_real = np.load(HUBERT_STAT_NPZ)
    fmt_cfg.model.representation_stat_mean_var_path = HUBERT_STAT_NPZ

    # 1. FMT 主模型
    fmt_model = load_checkpoint(build_fmt_model, fmt_cfg, FMT_CKPT_DIR, device)

    # 2. Vocos 声码器
    vocoder_model = load_checkpoint(build_vocoder_model, vocoder_cfg, VOCODER_CKPT_DIR, device)

    # 3. VQ tokenizer（RepCodec + safetensors）
    repcodec_cfg = fmt_cfg.model.repcodec
    tokenizer = RepCodec(cfg=repcodec_cfg)
    tokenizer.eval()
    safetensors.torch.load_model(tokenizer, TOKENIZER_CKPT)
    tokenizer.to(device)

    # 4. 组装 pipeline（绕过 __init__——其要求在线下载 HuBERT 等权重，改为手动装配）
    pipeline = object.__new__(VevoInferencePipeline)
    pipeline.device = device
    pipeline.ar_cfg = None
    pipeline.ar_model = None
    pipeline.fmt_cfg = fmt_cfg
    pipeline.fmt_model = fmt_model
    pipeline.vocoder_cfg = vocoder_cfg
    pipeline.mel_model = build_mel_model(vocoder_cfg, device)
    pipeline.vocoder_model = vocoder_model
    pipeline.content_tokenizer_ckpt_path = None
    pipeline.content_style_tokenizer_ckpt_path = TOKENIZER_CKPT
    pipeline.hubert_model = _load_hubert_local(device)
    pipeline.hubert_feat_norm_mean = torch.tensor(stat_real["mean"])
    pipeline.hubert_feat_norm_std = torch.tensor(stat_real["std"])
    pipeline.content_style_tokenizer = tokenizer

    _models = {"pipeline": pipeline, "device": device}
    _touch_last_used()
    logger.info(f"【Vevo服务】模型加载完成 | GPU: {_gpu_id} | 耗时 {time.time() - _t0:.2f}s")


def unload_model():
    """卸载模型释放显存（空闲超时/主动卸载时调用）。"""
    global _models
    # 早退陷阱修复：模型为 None 也执行缓存清扫（僵尸缓存自愈）
    from backend.core.gpu_picker import purge_gpu_caches
    if _models is None:
        purge_gpu_caches()
        return
    logger.info("【Vevo服务】卸载模型，释放显存")
    _models = None
    purge_gpu_caches()


def _load_wav(wav_path, device):
    """对照 vevo_utils.load_wav：24k 加载 + 16k 重采样。"""
    speech = librosa.load(wav_path, sr=24000)[0]
    speech_tensor = torch.tensor(speech).unsqueeze(0).to(device)
    speech16k = torchaudio.functional.resample(speech_tensor, 24000, 16000)
    return speech_tensor, speech16k


@torch.no_grad()
def _convert_sync(source_path: str, target_path: str, flow_matching_steps: int):
    """同步执行一次 Vevo-Timbre 转换。对照 vevo_utils.inference_fm。"""
    load_model()
    _touch_last_used()
    pipeline = _models["pipeline"]
    device = _models["device"]

    src_24k, src_16k = _load_wav(source_path, device)
    ref_24k, ref_16k = _load_wav(target_path, device)

    # 内容 token（源 + 目标参考），拼接 [ref, src]
    src_codecs, _ = pipeline.extract_hubert_codec(
        pipeline.content_style_tokenizer, src_16k, duration_reduction=False)
    ref_codecs, _ = pipeline.extract_hubert_codec(
        pipeline.content_style_tokenizer, ref_16k, duration_reduction=False)
    diffusion_input = torch.cat([ref_codecs, src_codecs], dim=1)

    # FMT 反扩散出 mel（prompt = 目标参考的 mel）
    prompt_mel = pipeline.extract_mel_feature(ref_24k)
    predict_mel = pipeline.fmt_model.reverse_diffusion(
        cond=pipeline.fmt_model.cond_emb(diffusion_input),
        prompt=prompt_mel,
        n_timesteps=flow_matching_steps,
    )

    # Vocos 声码器 → 波形 [1, T]
    wav = pipeline.vocoder_model(predict_mel.transpose(1, 2)).detach().cpu()[0]
    return wav, OUTPUT_SR


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _gpu_id, _main_service_url
    _gpu_id = os.environ.get("GPU_ID", "0")
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    # 启动期检查模型文件齐备（缺失直接崩，由 start_server.sh 报告）
    _check_model_files()

    if IS_WORKER:
        # worker 模式：注册/心跳/空闲卸载全由 supervisor 负责
        #（进程被杀即卸载；也不向主服务注册，否则与 supervisor 心跳
        #  撞同一 service_id，心跳字段互相覆盖）
        yield
        unload_model()
        return

    return


app = FastAPI(title="Vevo 音声转换独立服务", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model_loaded": _models is not None,
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/model/load")
async def model_load():
    def _run():
        # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
        from backend.core.gpu_picker import apply_picked_device
        apply_picked_device()
        with _infer_lock:
            load_model()
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _run)
        return {"success": True}
    except Exception as e:
        logger.error(f"【Vevo服务】模型加载失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload():
    with _infer_lock:
        unload_model()
    return {"success": True, "message": "已卸载模型"}


@app.get("/model/status")
async def model_status():
    loaded = _models is not None
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    return {"model_loaded": loaded, "vram_mb": vram_mb, "gpu_id": _gpu_id}


@app.post("/vc")
async def voice_convert(
        source_audio: str = Form(..., description="内容音频路径（要保留的话）"),
        target_audio: str = Form(..., description="目标音色参考音频路径"),
        flow_matching_steps: int = Form(DEFAULT_FM_STEPS,
                                        description=f"反扩散步数（默认{DEFAULT_FM_STEPS}，{MIN_FM_STEPS}-{MAX_FM_STEPS}）"),
):
    """执行一次音声转换：source 的内容/风格 + target 的音色。"""
    _t0 = time.time()

    if not source_audio or not os.path.exists(source_audio):
        raise HTTPException(status_code=400, detail=f"内容音频不存在: {source_audio}")
    if not target_audio or not os.path.exists(target_audio):
        raise HTTPException(status_code=400, detail=f"目标音色参考音频不存在: {target_audio}")

    steps = max(MIN_FM_STEPS, min(int(flow_matching_steps), MAX_FM_STEPS))

    logger.info(f"【Vevo请求】source={source_audio} | target={target_audio} | "
                f"flow_matching_steps={steps}")

    try:
        loop = asyncio.get_running_loop()

        def _run():
            # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            with _infer_lock:
                return _convert_sync(source_audio, target_audio, steps)

        wav, sr = await loop.run_in_executor(None, _run)
        _t_gen_end = time.time()

        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/vevo_{timestamp}.wav"
        torchaudio.save(output_path, wav.unsqueeze(0) if wav.dim() == 1 else wav, sr)
        _t_save_end = time.time()

        duration = wav.size(-1) / sr
        logger.info(f"【Vevo完成】输出: {output_path} | 时长: {duration:.2f}s | "
                    f"推理={(_t_gen_end - _t0):.2f}s 保存={(_t_save_end - _t_gen_end):.2f}s")
        return {"success": True, "audio_path": output_path, "sample_rate": sr,
                "duration": round(duration, 2)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"【Vevo服务】转换失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"detail": str(e)})


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        host = os.environ.get("VEVO_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【vevo worker】启动 | {host}:{port}")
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
            service_name="vevo",
            script_path=os.path.abspath(__file__),
            needed_mb=4500,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/vc"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("VEVO_PORT", "8308"))
        host = os.environ.get("VEVO_HOST", "127.0.0.1")
        port = int(os.environ.get("VEVO_PORT", "8308"))
        logger.info(f"【vevo supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
