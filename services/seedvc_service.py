#!/usr/bin/env python3
"""
Seed-VC 独立服务（音声转换 Voice Conversion）
使用 .venv 全局环境（transformers 4.57.3），运行在独立端口上（默认 8306）。
启动方式: ./start_server.sh start-seedvc
日志文件: logs/services/seedvc.log

输入: 内容音频 source.wav（要保留的话）+ 目标音色参考 target.wav（几秒~25s）
输出: 与 source 内容一致、音色=target 说话人 的转换音频。

模型组件（全部本地加载，绕过被墙的 HuggingFace——原 hf_utils.py 走 hf_hub_download）：
  - DiT 主模型（v1, XLS-R 内容编码器版）: models/voice_conversion/models/FireKeeper--seed-vc-v1/…/DiT_uvit_tat_xlsr_ema.pth
  - v1 config: archive/seed-vc/configs/presets/config_dit_mel_seed_uvit_xlsr_tiny.yml
  - 内容编码器 XLS-R 300M: models/voice_conversion/models/models/facebook--wav2vec2-xls-r-300m（transformers 本地加载，截取前 12 层）
  - 声码器 HiFiGAN（CosyVoice hift）: …/FunAudioGLM.../FunAudioLLM/CosyVoice-300M/hift.pt
  - 说话人提取 CAM++: campplus_cn_common.bin（192d，中文特训）

懒加载 + 推理线程锁 + 心跳注册 + 空闲卸载，与 fireredtts3_service.py 同构。
"""

import sys
import os

# 在导入任何模块之前：
# 1. munch 装在 lib/seedvc_deps（.venv site-packages 属 root 不可写），需 sys.path 注入
# 2. seed-vc 源码在 archive/seed-vc，其 modules/* 相对导入需仓库根在 sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv
_SEEDVC_DEPS = os.path.join(PROJECT_ROOT, "lib", "seedvc_deps")
_SEEDVC_SRC = os.path.join(PROJECT_ROOT, "archive", "seed-vc")
for _p in (_SEEDVC_DEPS, _SEEDVC_SRC):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import time
import traceback
import asyncio
import gc
import threading
import numpy as np
import torch
import torchaudio
import librosa
import yaml
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from contextlib import asynccontextmanager
from typing import Optional
import logging

# ========== 日志配置（统一走 backend.logger_config）==========
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "seedvc_service",
    os.path.join(SERVICES_LOG_DIR, 'seedvc.log'),
)

# ========== 模型路径 ==========
_VC_MODELS_DIR = os.path.join(PROJECT_ROOT, "models", "voice_conversion", "models")
SEEDVC_DIT_CKPT = os.path.join(
    _VC_MODELS_DIR, "FireKeeper--seed-vc-v1", "snapshots", "master",
    "Plachta", "Seed-VC", "DiT_uvit_tat_xlsr_ema.pth",
)
SEEDVC_DIT_CONFIG = os.path.join(
    _SEEDVC_SRC, "configs", "presets", "config_dit_mel_seed_uvit_xlsr_tiny.yml",
)
HIFT_CKPT = os.path.join(
    _VC_MODELS_DIR, "FireKeeper--seed-vc-v1", "snapshots", "master",
    "FunAudioLLM", "CosyVoice-300M", "hift.pt",
)
HIFT_CONFIG = os.path.join(_SEEDVC_SRC, "configs", "hifigan.yml")
CAMPPLUS_CKPT = os.path.join(
    _VC_MODELS_DIR, "FireKeeper--seed-vc-v1", "snapshots", "master",
    "funasr", "campplus", "campplus_cn_common.bin",
)
# XLS-R 内容编码器：ModelScope snapshot_download 的 cache_dir 嵌套了一层 models/（cache_dir 指向 …/models/voice_conversion/models）
XLSR_DIR = os.path.join(_VC_MODELS_DIR, "models", "facebook--wav2vec2-xls-r-300m", "snapshots", "master")

# Seed-VC v1 输出采样率 22050（config preprocess_params.sr）
OUTPUT_SR = 22050

# 全局模型容器（懒加载）
_models = None  # dict: dit(dict of submodels), semantic_fn, vocoder_fn, campplus_model, mel_fn, mel_fn_args
last_used_time = None
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：load_model() 同步阻塞，直接在 async handler 中执行会阻塞事件循环，
# 导致并发 /health 健康检查超时（误报"服务未启动"）。用线程锁串行化「加载+推理」临界区，
# 整体放入 executor，事件循环不被阻塞。（与 fireredtts3_service 同构）
_infer_lock = threading.Lock()

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))   # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))


def _check_model_files():
    """启动期检查权重文件齐备，缺失即拒绝启动（避免运行期才发现不可用）。"""
    required = [
        ("DiT 主模型", SEEDVC_DIT_CKPT),
        ("DiT config", SEEDVC_DIT_CONFIG),
        ("HiFiGAN 声码器", HIFT_CKPT),
        ("HiFiGAN config", HIFT_CONFIG),
        ("CAM++ 说话人模型", CAMPPLUS_CKPT),
        ("XLS-R 内容编码器", os.path.join(XLSR_DIR, "pytorch_model.bin")),
        ("XLS-R config", os.path.join(XLSR_DIR, "config.json")),
        ("XLS-R preprocessor", os.path.join(XLSR_DIR, "preprocessor_config.json")),
    ]
    missing = [f"{name}: {path}" for name, path in required if not os.path.exists(path)]
    if missing:
        raise FileNotFoundError("Seed-VC 模型文件缺失:\n  " + "\n  ".join(missing))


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
        logger.info("【Seed-VC服务】正在卸载模型...")
        _models = None
        last_used_time = None
        purge_gpu_caches()


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


def _semantic_fn_xlsr(model_name_dir: str, output_layer: int, device):
    """构建 XLS-R 内容编码器函数（本地目录加载，截取前 output_layer 层 encoder）。

    对照 archive/seed-vc/inference.py 的 'xlsr' 分支，仅把 from_pretrained
    的模型名换成本地目录（原实现走被墙的 HF hub）。
    """
    from transformers import Wav2Vec2FeatureExtractor, Wav2Vec2Model

    wav2vec_feature_extractor = Wav2Vec2FeatureExtractor.from_pretrained(model_name_dir)
    wav2vec_model = Wav2Vec2Model.from_pretrained(model_name_dir)
    wav2vec_model.encoder.layers = wav2vec_model.encoder.layers[:output_layer]
    wav2vec_model = wav2vec_model.to(device)
    wav2vec_model = wav2vec_model.eval()
    wav2vec_model = wav2vec_model.half()

    def semantic_fn(waves_16k):
        ori_waves_16k_input_list = [
            waves_16k[bib].cpu().numpy()
            for bib in range(len(waves_16k))
        ]
        ori_inputs = wav2vec_feature_extractor(ori_waves_16k_input_list,
                                               return_tensors="pt",
                                               return_attention_mask=True,
                                               padding=True,
                                               sampling_rate=16000).to(device)
        with torch.no_grad():
            ori_outputs = wav2vec_model(
                ori_inputs.input_values.half(),
            )
        S_ori = ori_outputs.last_hidden_state.float()
        return S_ori

    return semantic_fn


def load_model():
    """加载 Seed-VC v1 全链路（DiT + XLS-R + HiFiGAN + CAM++ + mel）。

    权重路径硬编码本地文件（见模块顶部常量），不依赖网络。
    加载前动态选卡：外部进程可能占满启动时分配的原卡。
    """
    global _models, _gpu_id

    if _models is not None:
        _touch_last_used()
        return

    from modules.commons import build_model, load_checkpoint, recursive_munch
    from modules.campplus.DTDNN import CAMPPlus
    from modules.hifigan.generator import HiFTGenerator
    from modules.hifigan.f0_predictor import ConvRNNF0Predictor
    from modules.audio import mel_spectrogram

    # 动态选卡（懒加载时各卡空闲情况可能已变化）
    if IS_WORKER:
        # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
        # 进程内唯一可见卡即选中卡，不再自行选卡
        _gpu_id = os.environ.get("GPU_ID", "0")
    else:
        from backend.core.gpu_picker import ensure_gpu_for_load
        new_gpu = ensure_gpu_for_load("seedvc", 3000)
        if new_gpu is None:
            raise RuntimeError("所有候选 GPU 显存不足（≥3000MB），无法加载模型")
        _gpu_id = str(new_gpu)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    logger.info("【Seed-VC服务】正在加载模型（v1/XLS-R）...")
    _t0 = time.time()

    config = yaml.safe_load(open(SEEDVC_DIT_CONFIG, "r"))
    model_params = recursive_munch(config["model_params"])
    model_params.dit_type = 'DiT'
    model = build_model(model_params, stage="DiT")

    # Load checkpoints
    model, _, _, _ = load_checkpoint(
        model,
        None,
        SEEDVC_DIT_CKPT,
        load_only_params=True,
        ignore_modules=[],
        is_distributed=False,
    )
    for key in model:
        model[key].eval()
        model[key].to(device)
    model.cfm.estimator.setup_caches(max_batch_size=1, max_seq_length=8192)

    # CAM++ 说话人提取
    campplus_model = CAMPPlus(feat_dim=80, embedding_size=192)
    campplus_model.load_state_dict(torch.load(CAMPPLUS_CKPT, map_location="cpu"))
    campplus_model.eval()
    campplus_model.to(device)

    # HiFiGAN 声码器（CosyVoice hift；原 inference.py 用相对路径 configs/hifigan.yml，这里绝对路径）
    hift_config = yaml.safe_load(open(HIFT_CONFIG, 'r'))
    hift_gen = HiFTGenerator(**hift_config['hift'], f0_predictor=ConvRNNF0Predictor(**hift_config['f0_predictor']))
    hift_gen.load_state_dict(torch.load(HIFT_CKPT, map_location='cpu'))
    hift_gen.eval()
    hift_gen.to(device)

    # XLS-R 内容编码器（v1 用，截取前 output_layer 层）
    output_layer = config['model_params']['speech_tokenizer']['output_layer']
    semantic_fn = _semantic_fn_xlsr(XLSR_DIR, output_layer, device)

    # mel 谱函数
    mel_fn_args = {
        "n_fft": config['preprocess_params']['spect_params']['n_fft'],
        "win_size": config['preprocess_params']['spect_params']['win_length'],
        "hop_size": config['preprocess_params']['spect_params']['hop_length'],
        "num_mels": config['preprocess_params']['spect_params']['n_mels'],
        "sampling_rate": config['preprocess_params']['sr'],
        "fmin": config['preprocess_params']['spect_params'].get('fmin', 0),
        "fmax": None if config['preprocess_params']['spect_params'].get('fmax', "None") == "None" else 8000,
        "center": False
    }
    to_mel = lambda x: mel_spectrogram(x, **mel_fn_args)

    _models = {
        "dit": model,
        "semantic_fn": semantic_fn,
        "vocoder_fn": hift_gen,
        "campplus_model": campplus_model,
        "mel_fn": to_mel,
        "mel_fn_args": mel_fn_args,
        "device": device,
    }
    _touch_last_used()
    logger.info(f"【Seed-VC服务】模型加载完成 | GPU: {_gpu_id} | 耗时 {time.time() - _t0:.2f}s")


def crossfade(chunk1: np.ndarray, chunk2: np.ndarray, overlap: int) -> np.ndarray:
    """块间交叉淡入淡出（照抄 inference.py）"""
    fade_out = np.cos(np.linspace(0, np.pi / 2, overlap)) ** 2
    fade_in = np.cos(np.linspace(np.pi / 2, 0, overlap)) ** 2
    if len(chunk2) < overlap:
        chunk2[:overlap] = chunk2[:overlap] * fade_in[:len(chunk2)] + (chunk1[-overlap:] * fade_out)[:len(chunk2)]
    else:
        chunk2[:overlap] = chunk2[:overlap] * fade_in + chunk1[-overlap:] * fade_out
    return chunk2


@torch.no_grad()
def _convert_sync(source_path: str, target_path: str,
                  diffusion_steps: int, length_adjust: float, inference_cfg_rate: float):
    """同步执行一次音声转换。对照 archive/seed-vc/inference.py::main 的核心循环。

    v1 非 f0_condition 分支（config f0_condition: false）：
      30s 分块 + 16 帧 overlap crossfade，输出 22050Hz。
    """
    load_model()
    _touch_last_used()

    m = _models
    model = m["dit"]
    semantic_fn = m["semantic_fn"]
    vocoder_fn = m["vocoder_fn"]
    campplus_model = m["campplus_model"]
    mel_fn = m["mel_fn"]
    device = m["device"]
    fp16 = device.type == "cuda"

    sr = m["mel_fn_args"]["sampling_rate"]
    hop_length = m["mel_fn_args"]["hop_size"]
    max_context_window = sr // hop_length * 30
    overlap_frame_len = 16
    overlap_wave_len = overlap_frame_len * hop_length

    source_audio = librosa.load(source_path, sr=sr)[0]
    ref_audio = librosa.load(target_path, sr=sr)[0]

    source_audio = torch.tensor(source_audio).unsqueeze(0).float().to(device)
    # 参考音频最多取 25s（照抄 inference.py）
    ref_audio = torch.tensor(ref_audio[:sr * 25]).unsqueeze(0).float().to(device)

    # 内容特征提取（>30s 时 5s overlap 分块）
    converted_waves_16k = torchaudio.functional.resample(source_audio, sr, 16000)
    if converted_waves_16k.size(-1) <= 16000 * 30:
        S_alt = semantic_fn(converted_waves_16k)
    else:
        overlapping_time = 5
        S_alt_list = []
        buffer = None
        traversed_time = 0
        while traversed_time < converted_waves_16k.size(-1):
            if buffer is None:
                chunk = converted_waves_16k[:, traversed_time:traversed_time + 16000 * 30]
            else:
                chunk = torch.cat(
                    [buffer, converted_waves_16k[:, traversed_time:traversed_time + 16000 * (30 - overlapping_time)]],
                    dim=-1)
            S_alt = semantic_fn(chunk)
            if traversed_time == 0:
                S_alt_list.append(S_alt)
            else:
                S_alt_list.append(S_alt[:, 50 * overlapping_time:])
            buffer = chunk[:, -16000 * overlapping_time:]
            traversed_time += 30 * 16000 if traversed_time == 0 else chunk.size(-1) - 16000 * overlapping_time
        S_alt = torch.cat(S_alt_list, dim=1)

    # 参考音频的内容特征 + CAM++ 说话人向量
    ori_waves_16k = torchaudio.functional.resample(ref_audio, sr, 16000)
    S_ori = semantic_fn(ori_waves_16k)

    mel = mel_fn(source_audio.to(device).float())
    mel2 = mel_fn(ref_audio.to(device).float())

    target_lengths = torch.LongTensor([int(mel.size(2) * length_adjust)]).to(mel.device)
    target2_lengths = torch.LongTensor([mel2.size(2)]).to(mel2.device)

    feat2 = torchaudio.compliance.kaldi.fbank(ori_waves_16k,
                                              num_mel_bins=80,
                                              dither=0,
                                              sample_frequency=16000)
    feat2 = feat2 - feat2.mean(dim=0, keepdim=True)
    style2 = campplus_model(feat2.unsqueeze(0))

    # Length regulation（v1 非 f0 分支：f0=None）
    cond, _, codes, commitment_loss, codebook_loss = model.length_regulator(
        S_alt, ylens=target_lengths, n_quantizers=3, f0=None)
    prompt_condition, _, codes, commitment_loss, codebook_loss = model.length_regulator(
        S_ori, ylens=target2_lengths, n_quantizers=3, f0=None)

    max_source_window = max_context_window - mel2.size(2)
    processed_frames = 0
    generated_wave_chunks = []
    while processed_frames < cond.size(1):
        chunk_cond = cond[:, processed_frames:processed_frames + max_source_window]
        is_last_chunk = processed_frames + max_source_window >= cond.size(1)
        cat_condition = torch.cat([prompt_condition, chunk_cond], dim=1)
        with torch.autocast(device_type=device.type, dtype=torch.float16 if fp16 else torch.float32):
            vc_target = model.cfm.inference(cat_condition,
                                            torch.LongTensor([cat_condition.size(1)]).to(mel2.device),
                                            mel2, style2, None, diffusion_steps,
                                            inference_cfg_rate=inference_cfg_rate)
            vc_target = vc_target[:, :, mel2.size(-1):]
        vc_wave = vocoder_fn(vc_target.float()).squeeze()
        vc_wave = vc_wave[None, :]
        if processed_frames == 0:
            if is_last_chunk:
                output_wave = vc_wave[0].cpu().numpy()
                generated_wave_chunks.append(output_wave)
                break
            output_wave = vc_wave[0, :-overlap_wave_len].cpu().numpy()
            generated_wave_chunks.append(output_wave)
            previous_chunk = vc_wave[0, -overlap_wave_len:]
            processed_frames += vc_target.size(2) - overlap_frame_len
        elif is_last_chunk:
            output_wave = crossfade(previous_chunk.cpu().numpy(), vc_wave[0].cpu().numpy(), overlap_wave_len)
            generated_wave_chunks.append(output_wave)
            processed_frames += vc_target.size(2) - overlap_frame_len
            break
        else:
            output_wave = crossfade(previous_chunk.cpu().numpy(), vc_wave[0, :-overlap_wave_len].cpu().numpy(),
                                    overlap_wave_len)
            generated_wave_chunks.append(output_wave)
            previous_chunk = vc_wave[0, -overlap_wave_len:]
            processed_frames += vc_target.size(2) - overlap_frame_len
    vc_wave = torch.tensor(np.concatenate(generated_wave_chunks))[None, :].float()

    # 归一化幅度到 [-1, 1]（hift 输出可能超界，torchaudio.save int16 会 clip）
    peak = vc_wave.abs().max()
    if peak > 1.0:
        vc_wave = vc_wave / peak

    return vc_wave, sr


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


app = FastAPI(title="Seed-VC 音声转换独立服务", lifespan=lifespan)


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
        diffusion_steps: int = Form(30, description="扩散步数（默认30，10-50）"),
        length_adjust: float = Form(1.0, description="时长调节（1.0=与源一致）"),
        inference_cfg_rate: float = Form(0.7, description="CFG 强度（默认0.7）"),
):
    """执行一次音声转换：source 的内容 + target 的音色。"""
    import time as _time
    _t0 = _time.time()

    if not source_audio or not os.path.exists(source_audio):
        raise HTTPException(status_code=400, detail=f"内容音频不存在: {source_audio}")
    if not target_audio or not os.path.exists(target_audio):
        raise HTTPException(status_code=400, detail=f"目标音色参考音频不存在: {target_audio}")

    # 参数容错
    diffusion_steps = max(1, min(int(diffusion_steps), 100))
    length_adjust = max(0.5, min(float(length_adjust), 2.0))
    inference_cfg_rate = max(0.0, min(float(inference_cfg_rate), 1.0))

    logger.info(f"【Seed-VC 请求】source={source_audio} | target={target_audio} | "
                f"steps={diffusion_steps} length={length_adjust} cfg={inference_cfg_rate}")

    try:
        loop = asyncio.get_running_loop()

        def _run():
            # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            with _infer_lock:
                return _convert_sync(source_audio, target_audio,
                                     diffusion_steps, length_adjust, inference_cfg_rate)

        vc_wave, sr = await loop.run_in_executor(None, _run)
        _t_gen_end = _time.time()

        # 保存临时文件（主服务取回后落地 outputs 并删除）
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/seedvc_{timestamp}.wav"
        torchaudio.save(output_path, vc_wave.cpu(), sr)
        _t_save_end = _time.time()

        duration = vc_wave.size(-1) / sr
        logger.info(f"【Seed-VC 完成】输出: {output_path} | 时长: {duration:.2f}s | "
                    f"推理={(_t_gen_end - _t0):.2f}s 保存={(_t_save_end - _t_gen_end):.2f}s "
                    f"总={(_t_save_end - _t0):.2f}s")

        return {"success": True, "audio_path": output_path, "sample_rate": sr,
                "duration": round(duration, 2)}

    except Exception as e:
        logger.error(f"【Seed-VC 异常】{type(e).__name__}: {e}")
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
        "service_id": "seedvc",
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
        host = os.environ.get("SEEDVC_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【seedvc worker】启动 | {host}:{port}")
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
            service_name="seedvc",
            script_path=os.path.abspath(__file__),
            needed_mb=3000,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/vc"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("SEEDVC_PORT", "8306"))
        host = os.environ.get("SEEDVC_HOST", "127.0.0.1")
        port = int(os.environ.get("SEEDVC_PORT", "8306"))
        logger.info(f"【seedvc supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
