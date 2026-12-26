#!/usr/bin/env python3
"""
MeanVC 独立服务（音声转换 Voice Conversion）
使用 .venv 全局环境，运行在独立端口上（默认 8307）。
启动方式: ./start_server.sh start-meanvc
日志文件: logs/services/meanvc.log

输入: 内容音频 source.wav（要保留的话）+ 目标音色参考 target.wav（建议 3~10s）
输出: 与 source 内容一致、音色=target 说话人 的转换音频（16kHz）。

模型组件（全部本地加载，不依赖网络）：
  - DiT 主模型 MeanFlow（14.1M）: models/voice_conversion/models/ASLP-lab--MeanVC/…/model_200ms.safetensors
    （meanvc_200ms.pt 与其同权重但是 TorchScript 归档，torch 2.8 拒绝 weights_only=True 加载，故用 safetensors）
  - 配置: archive/extracted/MeanVC-main/src/config/config_200ms.json
  - ASR 内容编码器 fastu2++（jit）: …/fastu2++.pt（kaldi fbank 流式分块推理）
  - SV 说话人模型 WavLM-Large + ECAPA 头（256d）:
      - 基座: models/voice_conversion/models/s3prl--converted_ckpts/wavlm_large.pt（s3prl 转换格式，
        绕过被墙的 torch.hub.load('s3prl/s3prl')）
      - 微调: models/voice_conversion/mscope_extra/models/rookie6667--wavlm_large_finetune/…/wavlm_large_finetune.pth
        （ModelScope 镜像，官方原链 Google Drive 不可达）
  - 声码器 vocos（jit）: …/vocos.pt

依赖注入（.venv site-packages 属 root 不可写）：
  - lib/meanvc_deps: ema_pytorch/jiwer/zhon/zhconv/rapidfuzz/funasr/kaldiio/torch_complex/
    encodec + 最小化 s3prl（仅 upstream/wavlm + interfaces + utility/helper，供离线加载）
  - wandb 用轻量 stub 替代（仅 src.model.trainer 训练路径需要，推理不用）

懒加载 + 推理线程锁 + 心跳注册 + 空闲卸载，与 seedvc_service.py 同构。
"""

import sys
import os

# 在导入任何模块之前：
# 1. 第三方依赖装在 lib/meanvc_deps（.venv site-packages 属 root 不可写），需 sys.path 注入
# 2. MeanVC 源码在 archive/extracted/MeanVC-main，其 src.* 绝对导入需仓库根在 sys.path
# 3. 其 src/infer/dit_kvcache.py 的 `from modules import ...` 是裸导入，需 src/infer 在 sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv
_MEANVC_DEPS = os.path.join(PROJECT_ROOT, "lib", "meanvc_deps")
_MEANVC_SRC = os.path.join(PROJECT_ROOT, "archive", "extracted", "MeanVC-main")
_MEANVC_INFER = os.path.join(_MEANVC_SRC, "src", "infer")
for _p in (_MEANVC_DEPS, _MEANVC_SRC, _MEANVC_INFER):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import time
import traceback
import asyncio
import gc
import threading
import types
import importlib.util
import numpy as np
import torch
import torch.nn as nn
import torchaudio
import librosa
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from contextlib import asynccontextmanager
from typing import Optional
import logging

# wandb 仅在 src.model.__init__ -> trainer 训练路径被 import，推理不需要；
# 用带 __spec__ 的空 stub 顶替，避免 accelerate.find_spec 抛 ValueError
if "wandb" not in sys.modules or sys.modules["wandb"].__spec__ is None:
    _spec = importlib.util.spec_from_loader("wandb", loader=None)
    _wandb_stub = types.ModuleType("wandb")
    _wandb_stub.__spec__ = _spec
    sys.modules["wandb"] = _wandb_stub

# ========== 日志配置（统一走 backend.logger_config）==========
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "meanvc_service",
    os.path.join(SERVICES_LOG_DIR, 'meanvc.log'),
)

# ========== 模型路径 ==========
_VC_MODELS_DIR = os.path.join(PROJECT_ROOT, "models", "voice_conversion", "models")
MEANVC_DIR = os.path.join(_VC_MODELS_DIR, "ASLP-lab--MeanVC", "snapshots", "master")
MEANVC_DIT_CKPT = os.path.join(MEANVC_DIR, "model_200ms.safetensors")
MEANVC_DIT_CONFIG = os.path.join(_MEANVC_SRC, "src", "config", "config_200ms.json")
MEANVC_ASR_CKPT = os.path.join(MEANVC_DIR, "fastu2++.pt")
MEANVC_VOCODER_CKPT = os.path.join(MEANVC_DIR, "vocos.pt")
# SV 模型（WavLM-Large 基座 + ECAPA 微调头）
S3PRL_WAVLM_CKPT = os.path.join(_VC_MODELS_DIR, "s3prl--converted_ckpts", "wavlm_large.pt")
SV_FINETUNE_CKPT = os.path.join(
    _VC_MODELS_DIR, "..", "mscope_extra", "models",
    "rookie6667--wavlm_large_finetune", "snapshots", "master", "wavlm_large_finetune.pth",
)

# MeanVC 输出采样率 16kHz（vocos 声码器）
OUTPUT_SR = 16000

# 分块大小固定为 20：DiT 训练时 chunk_size=20（config_200ms.json），其注意力处理器
# 硬编码了 -20 的 KV cache 截断与 chunk_indices 对齐逻辑，运行期改分块大小必然
# 形状崩溃（实测 chunk_size=100 报 tensor size mismatch）。故不作为可调参数暴露。
MEANVC_CHUNK_SIZE = 20

# 全局模型容器（懒加载）
_models = None  # dict: dit, vocos, asr_model, sv_model, mel_extractor, device
last_used_time = None
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：load_model() 同步阻塞，直接在 async handler 中执行会阻塞事件循环，
# 导致并发 /health 健康检查超时（误报"服务未启动"）。用线程锁串行化「加载+推理」临界区，
# 整体放入 executor，事件循环不被阻塞。（与 seedvc_service 同构）
_infer_lock = threading.Lock()

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))   # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))


def _check_model_files():
    """启动期检查权重文件齐备，缺失即拒绝启动（避免运行期才发现不可用）。"""
    required = [
        ("DiT 主模型(safetensors)", MEANVC_DIT_CKPT),
        ("DiT config", MEANVC_DIT_CONFIG),
        ("fastu2++ ASR", MEANVC_ASR_CKPT),
        ("vocos 声码器", MEANVC_VOCODER_CKPT),
        ("WavLM-Large 基座(s3prl)", S3PRL_WAVLM_CKPT),
        ("SV 微调权重", SV_FINETUNE_CKPT),
    ]
    missing = [f"{name}: {path}" for name, path in required if not os.path.exists(path)]
    if missing:
        raise FileNotFoundError("MeanVC 模型文件缺失:\n  " + "\n  ".join(missing))


def unload_model():
    """卸载模型，释放显存。

    与推理互斥：在 _infer_lock 保护下卸载，避免空闲检查/手动卸载与正在进行的
    推理并发操作同一模型实例导致 CUDA 竞态。"""
    global _models, last_used_time
    with _infer_lock:
        # 早退陷阱修复：模型为 None 也执行缓存清扫（僵尸缓存自愈）
        from backend.core.gpu_picker import purge_gpu_caches
        if _models is None:
            purge_gpu_caches()
            return
        logger.info("【MeanVC服务】正在卸载模型...")
        _models = None
        last_used_time = None
        purge_gpu_caches()


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


# ========== 特征提取（移植自 src/infer/infer_ref.py）==========

def _amp_to_db(x, min_level_db):
    min_level = np.exp(min_level_db / 20 * np.log(10))
    min_level = torch.ones_like(x) * min_level
    return 20 * torch.log10(torch.maximum(min_level, x))


def _normalize(S, max_abs_value, min_db):
    return torch.clamp((2 * max_abs_value) * ((S - min_db) / (-min_db)) - max_abs_value, -max_abs_value, max_abs_value)


class MelSpectrogramFeatures(nn.Module):
    """16kHz / n_fft 1024 / hop 160 / 80 mel，与 MeanVC 训练预处理一致。"""

    def __init__(self, sample_rate=16000, n_fft=1024, win_size=640, hop_length=160,
                 n_mels=80, fmin=0, fmax=8000, center=True):
        super().__init__()
        self.sample_rate = sample_rate
        self.n_fft = n_fft
        self.win_size = win_size
        self.hop_length = hop_length
        self.n_mels = n_mels
        self.fmin = fmin
        self.fmax = fmax
        self.center = center
        self.mel_basis = {}
        self.hann_window = {}

    def forward(self, y):
        dtype_device = str(y.dtype) + '_' + str(y.device)
        fmax_key = str(self.fmax) + '_' + dtype_device
        win_key = str(self.win_size) + '_' + dtype_device
        from librosa.filters import mel as librosa_mel_fn
        if fmax_key not in self.mel_basis:
            mel = librosa_mel_fn(sr=self.sample_rate, n_fft=self.n_fft,
                                 n_mels=self.n_mels, fmin=self.fmin, fmax=self.fmax)
            self.mel_basis[fmax_key] = torch.from_numpy(mel).to(dtype=y.dtype, device=y.device)
        if win_key not in self.hann_window:
            self.hann_window[win_key] = torch.hann_window(self.win_size).to(dtype=y.dtype, device=y.device)

        spec = torch.stft(y, self.n_fft, hop_length=self.hop_length, win_length=self.win_size,
                          window=self.hann_window[win_key], center=self.center,
                          pad_mode='reflect', normalized=False, onesided=True,
                          return_complex=False)
        spec = torch.sqrt(spec.pow(2).sum(-1) + 1e-6)
        spec = torch.matmul(self.mel_basis[fmax_key], spec)
        spec = _amp_to_db(spec, -115) - 20
        spec = _normalize(spec, 1, -115)
        return spec


def _extract_fbanks(wav, sample_rate=16000, mel_bins=80, frame_length=25, frame_shift=12.5):
    """kaldi fbank（×(1<<15) int16 尺度），照抄 infer_ref.py::extract_fbanks。"""
    import torchaudio.compliance.kaldi as kaldi
    wav = wav * (1 << 15)
    wav = torch.from_numpy(wav).unsqueeze(0)
    fbanks = kaldi.fbank(
        wav,
        frame_length=frame_length,
        frame_shift=frame_shift,
        snip_edges=True,
        num_mel_bins=mel_bins,
        energy_floor=0.0,
        dither=0.0,
        sample_frequency=sample_rate,
    )
    return fbanks.unsqueeze(0)


def _extract_features(asr_model, sv_model, mel_extractor, source_path, ref_path, device):
    """源音频 → ASR 流式 bn 特征（×4 插值）；参考音频 → 说话人嵌入 + prompt mel。"""
    source_wav, _ = librosa.load(source_path, sr=16000)
    source_fbanks = _extract_fbanks(source_wav, frame_shift=10).float().to(device)

    with torch.no_grad():
        offset = 0
        decoding_chunk_size = 5
        num_decoding_left_chunks = 2
        subsampling = 4
        context = 7
        stride = subsampling * decoding_chunk_size
        required_cache_size = decoding_chunk_size * num_decoding_left_chunks
        decoding_window = (decoding_chunk_size - 1) * subsampling + context
        att_cache = torch.zeros((0, 0, 0, 0), device=device)
        cnn_cache = torch.zeros((0, 0, 0, 0), device=device)

        bn_chunks = []
        for i in range(0, source_fbanks.shape[1], stride):
            fbank_chunk = source_fbanks[:, i:i + decoding_window, :]
            if fbank_chunk.shape[1] < required_cache_size:
                pad_size = required_cache_size - fbank_chunk.shape[1]
                fbank_chunk = torch.nn.functional.pad(
                    fbank_chunk, (0, 0, 0, pad_size), mode='constant', value=0.)
            encoder_output, att_cache, cnn_cache = asr_model.forward_encoder_chunk(
                fbank_chunk, offset, required_cache_size, att_cache, cnn_cache)
            offset += encoder_output.size(1)
            bn_chunks.append(encoder_output)

        bn = torch.cat(bn_chunks, dim=1)  # [1, T, 256]
        bn = bn.transpose(1, 2)
        bn = torch.nn.functional.interpolate(
            bn, size=int(bn.shape[2] * 4), mode='linear', align_corners=True)
        bn = bn.transpose(1, 2)

    ref_wav, _ = librosa.load(ref_path, sr=16000)
    ref_wav_tensor = torch.from_numpy(ref_wav).unsqueeze(0).to(device)

    with torch.no_grad():
        spk_emb = sv_model(ref_wav_tensor)  # [1, 256]
        prompt_mel = mel_extractor(ref_wav_tensor).transpose(1, 2)  # [1, T, 80]

    return bn, spk_emb, prompt_mel


@torch.inference_mode()
def _meanflow_inference(dit, vocos, bn, spk_emb, prompt_mel, chunk_size, steps, device):
    """MeanFlow 分块推理循环，照抄 infer_ref.py::inference。"""
    C_KV_CACHE_MAX_LEN = 100
    if steps == 1:
        timesteps = torch.tensor([1.0, 0.0], device=device)
    elif steps == 2:
        timesteps = torch.tensor([1.0, 0.8, 0.0], device=device)
    else:
        timesteps = torch.linspace(1.0, 0.0, steps + 1, device=device)

    seq_len = bn.shape[1]
    cache = None
    x_pred = []
    B = 1
    offset = 0
    kv_cache = None

    for start in range(0, seq_len, chunk_size):
        end = min(start + chunk_size, seq_len)
        bn_chunk = bn[:, start:end]

        x = torch.randn(B, bn_chunk.shape[1], 80, device=device, dtype=bn_chunk.dtype)

        for i in range(steps):
            t = timesteps[i]
            r = timesteps[i + 1]
            t_tensor = torch.full((B,), t, device=x.device)
            r_tensor = torch.full((B,), r, device=x.device)
            u, tmp_kv_cache = dit(x, t_tensor, r_tensor, cache=cache, cond=bn_chunk,
                                  spks=spk_emb, prompts=prompt_mel, offset=offset,
                                  is_inference=True, kv_cache=kv_cache)
            x = x - (t - r) * u

        kv_cache = tmp_kv_cache
        offset += x.shape[1]
        cache = x
        x_pred.append(x)

        if offset > 40 and kv_cache is not None and kv_cache[0][0].shape[2] > C_KV_CACHE_MAX_LEN:
            for i in range(len(kv_cache)):
                kv_cache[i] = (
                    kv_cache[i][0][:, :, -C_KV_CACHE_MAX_LEN:, :],
                    kv_cache[i][1][:, :, -C_KV_CACHE_MAX_LEN:, :],
                )

    x_pred = torch.cat(x_pred, dim=1)
    mel = x_pred.transpose(1, 2)
    mel = (mel + 1) / 2
    wav = vocos.decode(mel)
    return wav


def load_model():
    """加载 MeanVC 全链路（DiT + fastu2++ ASR + WavLM SV + vocos）。

    权重路径硬编码本地文件（见模块顶部常量），不依赖网络。
    加载前动态选卡：外部进程可能占满启动时分配的原卡。
    """
    global _models, _gpu_id

    if _models is not None:
        _touch_last_used()
        return

    import json
    from src.infer.dit_kvcache import DiT
    from src.model.utils import load_checkpoint
    from s3prl.upstream.wavlm.expert import UpstreamExpert

    # 动态选卡（懒加载时各卡空闲情况可能已变化）
    if IS_WORKER:
        # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
        # 进程内唯一可见卡即选中卡，不再自行选卡
        _gpu_id = os.environ.get("GPU_ID", "0")
    else:
        from backend.core.gpu_picker import ensure_gpu_for_load
        new_gpu = ensure_gpu_for_load("meanvc", 2500)
        if new_gpu is None:
            raise RuntimeError("所有候选 GPU 显存不足（≥2500MB），无法加载模型")
        _gpu_id = str(new_gpu)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    logger.info("【MeanVC服务】正在加载模型...")
    _t0 = time.time()

    # 1. DiT 主模型（safetensors 走 EMA 权重分支）
    with open(MEANVC_DIT_CONFIG) as f:
        model_config = json.load(f)
    dit = DiT(**model_config["model"])
    load_checkpoint(dit, MEANVC_DIT_CKPT, device="cpu", use_ema=True)
    dit = dit.float().to(device).eval()

    # 2. vocos 声码器（jit）
    vocos = torch.jit.load(MEANVC_VOCODER_CKPT).to(device)

    # 3. fastu2++ ASR 内容编码器（jit）
    asr_model = torch.jit.load(MEANVC_ASR_CKPT).to(device)

    # 4. SV 说话人模型：绕过被墙的 torch.hub.load('s3prl/s3prl')，
    #    直接用本地 s3prl 转换格式的 WavLM-Large 基座构建 UpstreamExpert
    from src.runtime.speaker_verification.verification import init_model as init_sv_model
    _orig_hub_load = torch.hub.load
    torch.hub.load = lambda repo, feat_type, *a, **kw: UpstreamExpert(S3PRL_WAVLM_CKPT)
    try:
        sv_model = init_sv_model('wavlm_large', SV_FINETUNE_CKPT)
    finally:
        torch.hub.load = _orig_hub_load
    sv_model = sv_model.to(device).eval()

    mel_extractor = MelSpectrogramFeatures().to(device)

    _models = {
        "dit": dit,
        "vocos": vocos,
        "asr_model": asr_model,
        "sv_model": sv_model,
        "mel_extractor": mel_extractor,
        "device": device,
    }
    _touch_last_used()
    logger.info(f"【MeanVC服务】模型加载完成 | GPU: {_gpu_id} | 耗时 {time.time() - _t0:.2f}s")


@torch.inference_mode()
def _convert_sync(source_path: str, target_path: str, chunk_size: int, steps: int):
    """同步执行一次音声转换。对照 archive/extracted/MeanVC-main/src/infer/infer_ref.py。"""
    load_model()
    _touch_last_used()

    m = _models
    device = m["device"]

    torch.manual_seed(42)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(42)

    # 参考音频最多取 10s（原文支持任意长度，限长降低 SV/内存开销）
    bn, spk_emb, prompt_mel = _extract_features(
        m["asr_model"], m["sv_model"], m["mel_extractor"],
        source_path, target_path, device)

    wav = _meanflow_inference(m["dit"], m["vocos"], bn, spk_emb, prompt_mel,
                              chunk_size, steps, device)

    # 归一化幅度到 [-1, 1]（vocos 输出可能超界，torchaudio.save int16 会 clip）
    peak = wav.abs().max()
    if peak > 1.0:
        wav = wav / peak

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


app = FastAPI(title="MeanVC 音声转换独立服务", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model_loaded": _models is not None,
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/vc")
async def voice_convert(
        source_audio: str = Form(..., description="内容音频路径（要保留的话）"),
        target_audio: str = Form(..., description="目标音色参考音频路径"),
        chunk_size: int = Form(MEANVC_CHUNK_SIZE, description=f"分块大小（固定 {MEANVC_CHUNK_SIZE}，模型训练期绑定值）"),
        steps: int = Form(2, description="MeanFlow 步数（默认2，1-4）"),
):
    """执行一次音声转换：source 的内容 + target 的音色。"""
    import time as _time
    _t0 = _time.time()

    if not source_audio or not os.path.exists(source_audio):
        raise HTTPException(status_code=400, detail=f"内容音频不存在: {source_audio}")
    if not target_audio or not os.path.exists(target_audio):
        raise HTTPException(status_code=400, detail=f"目标音色参考音频不存在: {target_audio}")

    # 参数容错：chunk_size 与模型训练期绑定（见 MEANVC_CHUNK_SIZE 注释），
    # 传入其他值会被强制回 20；steps 才是真正可调的质量/速度参数。
    chunk_size = MEANVC_CHUNK_SIZE
    steps = max(1, min(int(steps), 4))

    logger.info(f"【MeanVC 请求】source={source_audio} | target={target_audio} | "
                f"chunk_size={chunk_size} steps={steps}")

    try:
        loop = asyncio.get_running_loop()

        def _run():
            # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            with _infer_lock:
                return _convert_sync(source_audio, target_audio, chunk_size, steps)

        wav, sr = await loop.run_in_executor(None, _run)
        _t_gen_end = _time.time()

        # 保存临时文件（主服务取回后落地 outputs 并删除）
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/meanvc_{timestamp}.wav"
        torchaudio.save(output_path, wav.cpu(), sr)
        _t_save_end = _time.time()

        duration = wav.size(-1) / sr
        logger.info(f"【MeanVC 完成】输出: {output_path} | 时长: {duration:.2f}s | "
                    f"推理={(_t_gen_end - _t0):.2f}s 保存={(_t_save_end - _t_gen_end):.2f}s "
                    f"总={(_t_save_end - _t0):.2f}s")

        return {"success": True, "audio_path": output_path, "sample_rate": sr,
                "duration": round(duration, 2)}

    except Exception as e:
        logger.error(f"【MeanVC 异常】{type(e).__name__}: {e}")
        logger.error(f"【错误堆栈】\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {str(e)}")


@app.post("/model/load")
async def model_load():
    # load_model() 同步阻塞（CUDA 初始化、权重大量加载），直接在 async handler 中
    # 执行会冻结事件循环，期间 /health 等所有请求超时，主服务会误判本服务未启动。
    # 故放入线程池执行并复用 _infer_lock，与 /vc 推理路径一致。
    loop = asyncio.get_running_loop()

    def _sync_load():
        with _infer_lock:
            load_model()

    try:
        await loop.run_in_executor(None, _sync_load)
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload():
    if _models is None:
        return {"success": True, "message": "无模型加载"}
    # unload_model 含 gc.collect()+empty_cache，同样放入线程池避免阻塞事件循环
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, unload_model)
    return {"success": True, "message": "已卸载模型"}


@app.get("/model/status")
async def model_status():
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    idle_seconds = int(time.time() - last_used_time) if last_used_time else None
    return {
        "service_id": "meanvc",
        "model_loaded": _models is not None,
        "vram_used_mb": vram_mb,
        "last_used_time": last_used_time,
        "idle_seconds": idle_seconds,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        host = os.environ.get("MEANVC_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【meanvc worker】启动 | {host}:{port}")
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
            service_name="meanvc",
            script_path=os.path.abspath(__file__),
            needed_mb=2500,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/vc"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("MEANVC_PORT", "8307"))
        host = os.environ.get("MEANVC_HOST", "127.0.0.1")
        port = int(os.environ.get("MEANVC_PORT", "8307"))
        logger.info(f"【meanvc supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
