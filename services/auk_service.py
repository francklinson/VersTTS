#!/usr/bin/env python3
"""AuK 独立服务（腾讯混元开源语音生成+编辑基础模型，端口 8310）。

AuK 是 1.5B 的统一"生成+编辑"基础模型：零样本克隆 TTS、音色描述合成、
内容改词、歌词改写、音调/语速/音量编辑、情感/音色转换、去口音、
非言语声增删、耳语双向转换、语音增强、人声分离、目标说话人提取——
全部任务走同一个自然语言指令接口（ChatML messages + gen_seconds）。

模型组件（本地离线加载）：
  - AuK-Flash / AuK-Base 主模型（DiT，6.1GB safetensors）+ VAE（vae.safetensors，637MB）
    models/AuK/ckpts/AuK-Flash、models/AuK/ckpts/AuK
  - MLLM 文本编码器 Qwen2.5-Omni-3B（12GB）
    models/AuK/ckpts/Qwen2.5-Omni-3B
  - auk 包以 `pip install -e models/AuK --no-deps` 装进 .venv（torch 2.8 实测兼容）

显存策略：
  - bf16 无 offload 峰值 ~23GB，4090 24GB 放不下 → 硬编码 cpu_offload=True
  - offload 下推理峰值 ~17GB，空闲时常驻仅 ~0.6GB（权重搬回 CPU RAM ~14GB）
  - Flash（4 步蒸馏）默认；Base（32 步 + CFG）经 model_variant 参数切换，互斥懒加载

懒加载 + 推理线程锁 + 心跳注册 + 空闲卸载，与 vevo_service.py 同构。
"""

import os
import sys
import gc
import json
import time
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

from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR  # noqa: E402

SERVICE_NAME = "auk_service"
logger = setup_service_logger(
    SERVICE_NAME,
    os.path.join(SERVICES_LOG_DIR, 'auk.log'),
)

import torch  # noqa: E402
import torchaudio  # noqa: E402
from fastapi import FastAPI, Form, HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

# ---------- 模型路径（绝对路径，绕开 AuK config.yaml 里的仓库相对路径） ----------
AUK_REPO_DIR = os.path.join(PROJECT_ROOT, "models", "AuK")
AUK_CKPTS_DIR = os.path.join(AUK_REPO_DIR, "ckpts")
FLASH_CONFIG = os.path.join(AUK_CKPTS_DIR, "AuK-Flash", "config.yaml")
FLASH_CKPT = os.path.join(AUK_CKPTS_DIR, "AuK-Flash", "auk_flash.safetensors")
BASE_CONFIG = os.path.join(AUK_CKPTS_DIR, "AuK", "config.yaml")
BASE_CKPT = os.path.join(AUK_CKPTS_DIR, "AuK", "auk_base.safetensors")
QWEN_PATH = os.path.join(AUK_CKPTS_DIR, "Qwen2.5-Omni-3B")

OUTPUT_SR = 24000   # AuK VAE 目标采样率

# AuK 上游约束：源+目标约 30s 预算；服务端源音频上限放宽到 45s（超限提示截断）
MAX_SOURCE_SECONDS = 45.0
MAX_GEN_SECONDS = 30.0
MIN_GEN_SECONDS = 0.5

# gen_seconds 启发式：中文字符 ~4.5 字/秒，英文字符 ~14 字符/秒
ZH_CHARS_PER_SEC = 4.5
EN_CHARS_PER_SEC = 14.0

# ---------- 支持的任务模式 ----------
# 每个 mode 定义：指令模板（.format(**params)）、是否需要源/参考音频、时长推导策略
# 模板照官方 Cookbook 中文版（models/AuK/docs/COOKBOOK.md）
MODE_SPECS = {
    # ---- 语音生成 ----
    "zeroshot_tts": {
        "name": "零样本克隆",
        "needs_audio": "ref",          # 参考音频（克隆音色）
        "duration": "text_estimate",   # 按合成文本字数估算
    },
    "instruct_tts": {
        "name": "音色描述合成",
        "needs_audio": None,
        "duration": "text_estimate",
    },
    # ---- 内容编辑 ----
    "content_edit": {
        "name": "内容改词",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "lyric_edit": {
        "name": "歌词改写",
        "needs_audio": "source",
        "duration": "source_length",
    },
    # ---- 声学编辑 ----
    "pitch_edit": {
        "name": "音调调整",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "speed_edit": {
        "name": "语速调整",
        "needs_audio": "source",
        "duration": "speed_scaled",
    },
    "volume_edit": {
        "name": "音量调整",
        "needs_audio": "source",
        "duration": "source_length",
    },
    # ---- 副语言编辑 ----
    "emotion_edit": {
        "name": "情感转换",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "timbre_edit": {
        "name": "音色描述转换",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "deaccent": {
        "name": "去方言口音",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "nonverbal_remove": {
        "name": "删除非言语声",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "nonverbal_add": {
        "name": "增加非言语声",
        "needs_audio": "source",
        "duration": "source_stretch",  # 加声变长，源时长×1.15
    },
    "whisper_to_normal": {
        "name": "耳语转正常",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "normal_to_whisper": {
        "name": "正常转耳语",
        "needs_audio": "source",
        "duration": "source_length",
    },
    # ---- 增强与分离 ----
    "speech_enhance": {
        "name": "语音增强",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "speech_separation": {
        "name": "说话人分离",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "music_separation": {
        "name": "人声歌声提取",
        "needs_audio": "source",
        "duration": "source_length",
    },
    "target_speaker_extraction": {
        "name": "目标说话人提取",
        "needs_audio": "source",
        "duration": "source_length",
    },
    # ---- 逃生口 ----
    "raw": {
        "name": "自定义指令",
        "needs_audio": "optional",
        "duration": "explicit",        # 必须显式给 gen_seconds
    },
}


def _check_model_files():
    """启动期检查权重文件齐备，缺失即拒绝启动。"""
    required = [
        ("AuK-Flash config", FLASH_CONFIG),
        ("AuK-Flash 权重", FLASH_CKPT),
        ("Qwen2.5-Omni-3B config", os.path.join(QWEN_PATH, "config.json")),
        ("Qwen2.5-Omni-3B index", os.path.join(QWEN_PATH, "model.safetensors.index.json")),
        ("Qwen2.5-Omni-3B shard 1", os.path.join(QWEN_PATH, "model-00001-of-00003.safetensors")),
        ("Qwen2.5-Omni-3B shard 2", os.path.join(QWEN_PATH, "model-00002-of-00003.safetensors")),
        ("Qwen2.5-Omni-3B shard 3", os.path.join(QWEN_PATH, "model-00003-of-00003.safetensors")),
    ]
    optional = [
        ("AuK-Base config", BASE_CONFIG),
        ("AuK-Base 权重", BASE_CKPT),
    ]
    missing = [(n, p) for n, p in required if not os.path.isfile(p)]
    if missing:
        for n, p in missing:
            logger.error(f"【AuK服务】缺失模型文件: {n} -> {p}")
        raise FileNotFoundError(f"AuK 必需模型文件缺失: {[n for n, _ in missing]}")
    for n, p in optional:
        if not os.path.isfile(p):
            logger.warning(f"【AuK服务】可选文件缺失（Base 变体不可用）: {n} -> {p}")
    logger.info("【AuK服务】模型文件检查通过（Flash 就绪）")


# ---------- 全局模型容器（懒加载，variant 互斥） ----------
_engine = None          # dict: {"variant": "flash"/"base", "infer": AukInfer}
last_used_time = None
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：variant 切换要卸载旧引擎，必须与推理互斥
_infer_lock = threading.Lock()

IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))    # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


def _variant_paths(variant: str):
    if variant == "base":
        return BASE_CONFIG, BASE_CKPT
    return FLASH_CONFIG, FLASH_CKPT


def load_model(variant: str = "flash"):
    """加载 AuK 引擎（懒加载；variant 切换时先卸载旧引擎）。

    加载前动态选卡：cpu_offload 推理峰值 ~17GB，外部进程可能占满启动时分配的原卡。
    """
    global _engine, _gpu_id
    variant = "base" if variant == "base" else "flash"
    if _engine is not None and _engine["variant"] == variant:
        _touch_last_used()
        return
    if _engine is not None:
        logger.info(f"【AuK服务】切换变体 {_engine['variant']} -> {variant}，先卸载旧引擎")
        unload_model()

    # 动态选卡（懒加载时各卡空闲情况可能已变化；AuK cpu_offload 峰值 ~17GB）
    if IS_WORKER:
        # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
        # 进程内唯一可见卡即选中卡，不再自行选卡
        _gpu_id = os.environ.get("GPU_ID", "0")
    else:
        from backend.core.gpu_picker import ensure_gpu_for_load
        new_gpu = ensure_gpu_for_load("auk", 17000)
        if new_gpu is None:
            raise RuntimeError("所有候选 GPU 显存不足（≥17000MB），无法加载模型")
        _gpu_id = str(new_gpu)

    config_path, ckpt_path = _variant_paths(variant)
    if not os.path.isfile(config_path) or not os.path.isfile(ckpt_path):
        raise FileNotFoundError(f"AuK-{variant} 模型文件缺失: {ckpt_path}")

    from auk.infer.infer_auk import AukInfer

    logger.info(f"【AuK服务】正在加载 AuK-{variant}（cpu_offload=True）...")
    _t0 = time.time()
    engine = AukInfer(
        config_path,
        ckpt_path,
        device="cuda",
        dtype="bf16",
        cpu_offload=True,
        qwen_path=QWEN_PATH,   # 显式绝对路径，绕开 config.yaml 的仓库相对路径
    )
    _engine = {"variant": variant, "infer": engine}
    _touch_last_used()
    logger.info(f"【AuK服务】AuK-{variant} 加载完成 | GPU: {_gpu_id} | 耗时 {time.time() - _t0:.1f}s")


def unload_model():
    """卸载模型释放显存与 CPU RAM（offload 权重约 14GB 在 CPU 侧，靠 gc 回收）。"""
    global _engine
    # 早退陷阱修复：模型为 None 也执行缓存清扫（僵尸缓存自愈）
    from backend.core.gpu_picker import purge_gpu_caches
    if _engine is None:
        purge_gpu_caches()
        return
    variant = _engine["variant"]
    _engine = None
    from backend.core.gpu_picker import purge_gpu_caches
    purge_gpu_caches()


# ---------- 指令模板拼接 ----------
def _build_instruction(mode: str, p: dict) -> str:
    """按 mode 把结构化参数拼成 AuK 自然语言指令（中文模板，Cookbook 原版）。"""
    if mode == "zeroshot_tts":
        text = p.get("text", "").strip()
        return f"Say the following with the same voice: '{text}'"
    if mode == "instruct_tts":
        desc = p.get("voice_description", "").strip()
        text = p.get("text", "").strip()
        return f'请基于下面的描述: "{desc}",生成语音内容"{text}".'
    if mode == "content_edit":
        orig = p.get("original_text", "").strip()
        new = p.get("new_text", "").strip()
        return f"把'{orig}'改成'{new}'"
    if mode == "lyric_edit":
        orig = p.get("original_lyric", "").strip()
        new = p.get("new_lyric", "").strip()
        return f'把这段歌词中的"{orig}"改成"{new}"。'
    if mode == "pitch_edit":
        direction = "升高" if p.get("direction", "up") == "up" else "降低"
        semitones = p.get("semitones", 2)
        return f"将音调{direction}{semitones}个半音。"
    if mode == "speed_edit":
        speed = p.get("speed", 1.0)
        return f"将语速调整为{speed}倍。"
    if mode == "volume_edit":
        direction = "升高" if p.get("direction", "up") == "up" else "降低"
        db = p.get("decibels", 10)
        return f"将音量{direction}{db}分贝。"
    if mode == "emotion_edit":
        emotion = p.get("emotion", "开心")
        return f"将情感转变为{emotion}。"
    if mode == "timbre_edit":
        desc = p.get("timbre_description", "").strip()
        return f'请将这段音频的音色修改为符合以下描述的声音："{desc}"。'
    if mode == "deaccent":
        return "请把方言腔改成标准普通话发音,音色维持一致。"
    if mode == "nonverbal_remove":
        sound = p.get("sound_type", "换气声")
        return f"删除音频中所有的{sound}。"
    if mode == "nonverbal_add":
        sound = p.get("sound_type", "咳嗽声")
        position = "开头" if p.get("position", "beginning") == "beginning" else "结尾"
        return f"在语音{position}增加{sound}。"
    if mode == "whisper_to_normal":
        return "把这段耳语转换成正常说话的声音。"
    if mode == "normal_to_whisper":
        return "用小声耳语的方式把这段话说出来。"
    if mode == "speech_enhance":
        sub = p.get("enhance_mode", "full")
        if sub == "denoise":
            return "请只去除背景噪声，保留其他内容，输出等长结果。"
        if sub == "dereverb":
            return "请只去除房间混响，保留其他内容，输出等长结果。"
        if sub == "restore":
            issue = p.get("issue_type", "电话感")
            return f"请修复这段音频的{issue}，恢复自然清晰的人声。"
        return "请保留所有说话人，去除噪声和混响，输出等长的纯净语音。"
    if mode == "speech_separation":
        n = p.get("speaker_order", 1)
        return f"只保留第{n}个开始说话的人，去掉其余说话人。"
    if mode == "music_separation":
        sub = p.get("extract_mode", "singing")
        if sub == "all_vocals":
            return "请保留所有人声，包括说话和歌唱，其余声音都去掉。"
        return "请只保留歌声，其余声音都去掉。"
    if mode == "target_speaker_extraction":
        content = p.get("speaker_content", "").strip()
        return f'请只保留说"{content}"的人，去掉其他说话人。'
    if mode == "raw":
        return p.get("raw_instruction", "").strip()
    raise ValueError(f"未知任务模式: {mode}")


# ---------- 参数校验与 gen_seconds 推导 ----------
def _validate_params(mode: str, p: dict):
    """按 mode 校验必填参数，返回错误信息（None 表示通过）。"""
    if mode == "zeroshot_tts":
        if not p.get("text", "").strip():
            return "缺少合成文本 text"
    elif mode == "instruct_tts":
        if not p.get("voice_description", "").strip():
            return "缺少音色描述 voice_description"
        if not p.get("text", "").strip():
            return "缺少合成文本 text"
    elif mode == "content_edit":
        if not p.get("original_text", "").strip() or not p.get("new_text", "").strip():
            return "内容改词需要 original_text 和 new_text"
    elif mode == "lyric_edit":
        if not p.get("original_lyric", "").strip() or not p.get("new_lyric", "").strip():
            return "歌词改写需要 original_lyric 和 new_lyric"
    elif mode == "timbre_edit":
        if not p.get("timbre_description", "").strip():
            return "缺少音色描述 timbre_description"
    elif mode == "nonverbal_add":
        if not p.get("sound_type", "").strip():
            return "缺少声音类型 sound_type"
    elif mode == "target_speaker_extraction":
        if not p.get("speaker_content", "").strip():
            return "缺少目标说话内容 speaker_content"
    elif mode == "raw":
        if not p.get("raw_instruction", "").strip():
            return "raw 模式需要 raw_instruction"
    return None


def _audio_duration(path: str) -> float:
    info = torchaudio.info(path)
    return info.num_frames / info.sample_rate


def _estimate_tts_seconds(text: str) -> float:
    """按中英文字符占比估算合成时长。"""
    zh = sum(1 for c in text if '一' <= c <= '鿿')
    total = max(1, len(text))
    zh_ratio = zh / total
    # 中英混合按占比线性插值每秒字符数
    chars_per_sec = ZH_CHARS_PER_SEC * zh_ratio + EN_CHARS_PER_SEC * (1 - zh_ratio)
    return max(MIN_GEN_SECONDS, min(MAX_GEN_SECONDS, math.ceil(len(text) / chars_per_sec)))


def _resolve_gen_seconds(mode: str, p: dict, audio_path, explicit: float) -> float:
    """推导目标生成时长。explicit 显式指定优先。"""
    if explicit and explicit > 0:
        return max(MIN_GEN_SECONDS, min(MAX_GEN_SECONDS, float(explicit)))

    spec = MODE_SPECS[mode]
    strategy = spec["duration"]
    if strategy == "explicit":
        raise ValueError("raw 模式必须显式指定 gen_seconds")

    if strategy == "text_estimate":
        return _estimate_tts_seconds(p.get("text", ""))

    # 以下都需要源音频时长
    if not audio_path or not os.path.isfile(audio_path):
        raise ValueError(f"模式 {mode} 需要源音频")
    src_sec = _audio_duration(audio_path)
    if src_sec > MAX_SOURCE_SECONDS:
        raise ValueError(
            f"源音频时长 {src_sec:.1f}s 超过 {MAX_SOURCE_SECONDS:.0f}s 上限（AuK 源+目标约 30s 预算），请先截断"
        )

    if strategy == "speed_scaled":
        speed = max(0.5, min(2.0, float(p.get("speed", 1.0))))
        return max(MIN_GEN_SECONDS, min(MAX_GEN_SECONDS, src_sec / speed))
    if strategy == "source_stretch":
        # 加非言语声输出变长，给 15% 余量
        return max(MIN_GEN_SECONDS, min(MAX_GEN_SECONDS, src_sec * 1.15))
    return max(MIN_GEN_SECONDS, min(MAX_GEN_SECONDS, src_sec))


# ---------- 推理 ----------
@torch.no_grad()
def _generate_sync(mode: str, instruction_params: dict, audio_path, gen_seconds, seed, variant):
    """同步执行一次 AuK 生成。"""
    load_model(variant)
    _touch_last_used()
    engine = _engine["infer"]

    instruction = _build_instruction(mode, instruction_params)
    content = [{"type": "text", "text": instruction}]
    if audio_path:
        content.append({"type": "audio", "audio": audio_path})
    messages = [{"role": "user", "content": content}]

    _t0 = time.time()
    audio, sr = engine.generate(messages, gen_seconds=gen_seconds, seed=seed)
    _t_infer = time.time() - _t0

    duration = audio.size(-1) / sr
    logger.info(f"【AuK推理】mode={mode} | variant={_engine['variant']} | "
                f"目标时长={gen_seconds:.1f}s 实际={duration:.2f}s | 推理={_t_infer:.1f}s")
    return audio, sr, instruction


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


app = FastAPI(title="AuK 语音生成与编辑独立服务", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model_loaded": _engine is not None,
        "variant": _engine["variant"] if _engine else None,
        "modes": list(MODE_SPECS.keys()),
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/model/load")
async def model_load(variant: str = Form("flash")):
    def _run():
        # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
        from backend.core.gpu_picker import apply_picked_device
        apply_picked_device()
        with _infer_lock:
            load_model(variant)
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _run)
        return {"success": True, "variant": _engine["variant"] if _engine else None}
    except Exception as e:
        logger.error(f"【AuK服务】模型加载失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload():
    with _infer_lock:
        unload_model()
    return {"success": True, "message": "已卸载模型"}


@app.get("/model/status")
async def model_status():
    loaded = _engine is not None
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    return {
        "model_loaded": loaded,
        "variant": _engine["variant"] if _engine else None,
        "vram_mb": vram_mb,
        "gpu_id": _gpu_id,
    }


@app.post("/generate")
async def generate(
        mode: str = Form(..., description=f"任务模式: {', '.join(MODE_SPECS.keys())}"),
        instruction_params: str = Form("{}", description="结构化参数 JSON（各 mode 不同）"),
        audio: str = Form(None, description="源/参考音频的服务器路径"),
        gen_seconds: float = Form(None, description="显式目标时长（可选，覆盖自动推导）"),
        seed: int = Form(None, description="随机种子（可选）"),
        model_variant: str = Form("flash", description="模型变体 flash/base"),
):
    """执行一次 AuK 生成。所有任务共用本端点，由 mode 决定指令模板。"""
    _t0 = time.time()

    if mode not in MODE_SPECS:
        raise HTTPException(status_code=400, detail=f"未知任务模式: {mode}（支持: {', '.join(MODE_SPECS.keys())}）")

    try:
        p = json.loads(instruction_params) if instruction_params else {}
        if not isinstance(p, dict):
            raise ValueError("instruction_params 必须是 JSON 对象")
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"instruction_params JSON 解析失败: {e}")

    err = _validate_params(mode, p)
    if err:
        raise HTTPException(status_code=400, detail=err)

    # 音频必要性检查
    spec = MODE_SPECS[mode]
    if spec["needs_audio"] in ("source", "ref"):
        if not audio or not os.path.exists(audio):
            raise HTTPException(status_code=400, detail=f"模式 {mode} 需要有效的音频文件: {audio}")
    if audio and not os.path.exists(audio):
        raise HTTPException(status_code=400, detail=f"音频文件不存在: {audio}")

    try:
        gen_sec = _resolve_gen_seconds(mode, p, audio, gen_seconds)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    variant = "base" if model_variant == "base" else "flash"
    logger.info(f"【AuK请求】mode={mode}({spec['name']}) | audio={audio} | "
                f"gen_seconds={gen_sec:.1f} | seed={seed} | variant={variant}")

    try:
        loop = asyncio.get_running_loop()

        def _run():
            with _infer_lock:
                return _generate_sync(mode, p, audio, gen_sec, seed, variant)

        wav, sr, instruction = await loop.run_in_executor(None, _run)
        _t_gen_end = time.time()

        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/auk_{timestamp}.wav"
        torchaudio.save(output_path, wav.unsqueeze(0) if wav.dim() == 1 else wav, sr)
        _t_save_end = time.time()

        duration = wav.size(-1) / sr
        logger.info(f"【AuK完成】输出: {output_path} | 时长: {duration:.2f}s | "
                    f"推理={(_t_gen_end - _t0):.1f}s 保存={(_t_save_end - _t_gen_end):.1f}s | 指令: {instruction[:80]}")
        return {
            "success": True,
            "audio_path": output_path,
            "sample_rate": sr,
            "duration": round(duration, 2),
            "instruction": instruction,
            "variant": _engine["variant"] if _engine else variant,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"【AuK服务】生成失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"detail": str(e)})


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        host = os.environ.get("AUK_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【auk worker】启动 | {host}:{port}")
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
            service_name="auk",
            script_path=os.path.abspath(__file__),
            needed_mb=17000,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/generate"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("AUK_PORT", "8310"))
        host = os.environ.get("AUK_HOST", "127.0.0.1")
        port = int(os.environ.get("AUK_PORT", "8310"))
        logger.info(f"【auk supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
