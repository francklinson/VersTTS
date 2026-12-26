#!/usr/bin/env python3
"""Ming-3.0-tts 独立微服务（端口 8323）。

蚂蚁 inclusionAI Ming-3.0-tts-0.5B（MIT 许可，2026-10 开源）：Qwen2.5-0.5B
主干 + DiT 音频头（ditar）+ AudioVAE 音频 tokenizer（44.1kHz）+ CAM++ 说话人
编码器。八种任务模式（本服务暴露七种，MULTILINGUAL 与 TTS 同链路、仅多一个
language_id，前端暂不做专门入口）：

  tts          零样本克隆（prompt 音频 + 精确文字稿，use_spk_emb）
  voice_design 音色设计（自然语言描述凭空创造音色）
  freeform     自然语言指令控制（无结构化约束）
  emotion      情感控制（高兴/悲伤/愤怒/恐惧/厌恶/惊讶/中性）
  dialect      方言（川渝方言 chuanyu dialect / 粤语 cantonese）
  ip           内置付费级音色（灵小柔/灵小安/US_Emma/UK_George 等）
  basic        基础属性控制（speed/pitch/volume）

文本可内联 14 种副语言标签：[Laughter][Cough][Sigh][Breathing][Uhm] 等，
TN 管线会绕开标签只正则化周围文本。

环境（与主 .venv 完全隔离，2026-10-30 本地验证通过）：
  envs/Ming-3.0-tts/          推理代码（GitHub inclusionAI/Ming-3.0-tts）
  envs/Ming-3.0-tts/.venv     独立 venv（Python 3.11 + torch 2.6.0 + pynini 2.1.6）
  models/Ming-3.0-tts-0.5B/   权重（~3GB，含 campplus.onnx）

显存峰值 ~5.5GB；官方 infer 实测速度约 10-12 it/s（首次含 prompt 预热偏慢）。
懒加载 + 推理线程锁 + 心跳注册 + 空闲卸载，supervisor/worker 子进程隔离
（见文件尾），与 yue_service.py 同构（同为独立 venv、不 import backend 包）。
"""

import os
import sys
import time
import threading
import asyncio
import logging
import random
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

os.chdir(PROJECT_ROOT)

# ---------- 推理代码入 path（ming_tts 内 `from frontend... import` 相对仓库根解析） ----------
MING_SRC = os.path.join(PROJECT_ROOT, "envs", "Ming-3.0-tts")
if MING_SRC not in sys.path:
    sys.path.insert(0, MING_SRC)

# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv

# ---------- 日志（本服务不依赖 backend 包，独立实现同构日志器） ----------
LOG_DIR = os.path.join(PROJECT_ROOT, "logs", "services")
os.makedirs(LOG_DIR, exist_ok=True)

logger = logging.getLogger("mingtts_service")
logger.setLevel(logging.INFO)
logger.propagate = False
if not logger.handlers:
    _handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "mingtts.log"),
        maxBytes=50 * 1024 * 1024, backupCount=5, encoding="utf-8",
    )
    _handler.setFormatter(logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    logger.addHandler(_handler)

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402
import torch  # noqa: E402
from fastapi import FastAPI, Form, HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

# ---------- 模型路径 ----------
MING_MODEL_DIR = os.path.join(PROJECT_ROOT, "models", "Ming-3.0-tts-0.5B")

OUTPUT_SR = 44100          # AudioVAE 固定 44.1kHz
NEEDED_MB = 7000           # 峰值 ~5.5GB，选卡门槛留余量

# 任务模式（MULTILINGUAL 复用 tts，前端未做专门入口）
VALID_MODES = ("tts", "voice_design", "freeform", "emotion", "dialect", "ip", "basic")

EMOTION_VALUES = ("高兴", "悲伤", "愤怒", "恐惧", "厌恶", "惊讶", "中性")
DIALECT_VALUES = {"chuanyu": "chuanyu dialect", "cantonese": "cantonese",
                  "chuanyu dialect": "chuanyu dialect"}
# 内置音色全集（cookbooks/instructions.md 完整表；服务端只校验非空，不限制枚举——
# 官方表可能扩充，前端下拉给推荐子集）
IP_VOICE_RECOMMENDED = (
    "灵小柔", "灵小安", "灵语汐", "灵小萌", "灵小雅", "花小呗", "灵韵",
    "妩媚妲己", "灵婉", "灵小月", "灵朵儿", "灵小锋", "灵小川", "灵小甄", "灵小知",
    "US_Emma", "UK_George", "UK_Charlotte",
)

# 全局模型容器（懒加载）
_tts = None               # MingTTS 实例
last_used_time = None
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：避免并发推理显存溢出，且懒加载阻塞时不拖死 /health
_infer_lock = threading.Lock()

# ---------- 空闲超时配置 ----------
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))    # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))


def _load_gpu_picker():
    """按文件路径加载 gpu_picker（模块自身无 backend 依赖，本服务不 import backend 包）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "gpu_picker", os.path.join(PROJECT_ROOT, "backend", "core", "gpu_picker.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _check_model_files():
    """启动期检查权重文件齐备，缺失即拒绝启动（避免运行期才发现不可用）。"""
    required = [
        ("模型 config", os.path.join(MING_MODEL_DIR, "config.json")),
        ("模型权重", os.path.join(MING_MODEL_DIR, "model.safetensors")),
        ("说话人编码器", os.path.join(MING_MODEL_DIR, "campplus.onnx")),
        ("推理代码 ming_tts", os.path.join(MING_SRC, "ming_tts.py")),
        ("副语言标签 toolkit", os.path.join(MING_SRC, "frontend", "toolkit.py")),
    ]
    missing = [(n, p) for n, p in required if not os.path.isfile(p)]
    if missing:
        for n, p in missing:
            logger.error(f"【MingTTS服务】缺失模型文件: {n} -> {p}")
        raise FileNotFoundError(f"Ming-3.0-tts 模型文件缺失: {[n for n, _ in missing]}")
    logger.info("【MingTTS服务】模型文件检查通过")


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


def load_model():
    """加载 Ming-3.0-tts-0.5B（~3GB 权重，首次约 30-60s 含 pynini FST 预热）。

    worker 模式下卡由 supervisor 经 CUDA_VISIBLE_DEVICES 注入（本地索引恒为
    0），不再自行选卡。
    """
    global _tts, _gpu_id
    if _tts is not None:
        _touch_last_used()
        return

    from ming_tts import MingTTS

    if IS_WORKER:
        _gpu_id = os.environ.get("GPU_ID", "0")
    else:
        new_gpu = _load_gpu_picker().ensure_gpu_for_load("mingtts", NEEDED_MB)
        if new_gpu is None:
            raise RuntimeError(f"所有候选 GPU 显存不足（≥{NEEDED_MB}MB），无法加载模型")
        _gpu_id = str(new_gpu)

    # worker 单卡可见时进程内唯一可见卡即选中卡（本地索引 0）
    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    _t0 = time.time()
    _tts = MingTTS(
        MING_MODEL_DIR,
        device=device,
        text_normalization=True,   # pynini 中文文本正则化（数字/符号→读法）
        cache_prompts=True,        # 相同参考音频跨请求复用 latent/说话人嵌入
    )
    _touch_last_used()
    logger.info(f"【MingTTS服务】模型就绪 | GPU: {_gpu_id} | 耗时 {time.time() - _t0:.2f}s")


def unload_model():
    """卸载模型释放显存（空闲超时/主动卸载时调用）。"""
    global _tts
    _load_gpu_picker().purge_gpu_caches()
    # 早退陷阱修复：模型为 None 也执行缓存清扫（僵尸缓存自愈）
    if _tts is None:
        return
    logger.info("【MingTTS服务】卸载模型，释放显存")
    try:
        del _tts
    except Exception as e:
        logger.warning(f"【MingTTS服务】卸载异常（忽略）: {e}")
    _tts = None


def _seed_everything(seed: int):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)


def _controls_for_mode(mode: str, params: dict):
    """把表单参数映射为 MingTTS 的 controls dict（结构化任务的受限字段）。"""
    if mode == "voice_design":
        return {"style": params["style"]}
    if mode == "emotion":
        return {"emotion": params["emotion"]}
    if mode == "dialect":
        return {"dialect": DIALECT_VALUES[params["dialect"]]}
    if mode == "ip":
        return {"ip": params["ip"]}
    if mode == "basic":
        controls = {}
        for key in ("speed", "pitch", "volume"):
            v = params.get(key)
            if v:
                controls[key] = v
        return controls
    return None


def _generate_sync(mode: str, text: str, params: dict, seed):
    """同步执行一次合成（含懒加载），返回 (audio_ndarray, sample_rate)。

    直接把原始参数交给 MingTTS.synthesize（其内部经
    tts_tasks.build_task_generation_kwargs 解析任务指令），不要在外面
    预构建 request dict——那是 synthesize 的内部数据流。
    """
    load_model()
    _touch_last_used()

    task = {"tts": "TTS", "voice_design": "VOICE_DESIGN", "freeform": "FREEFORM",
            "emotion": "EMOTION", "dialect": "DIALECT", "ip": "IP",
            "basic": "BASIC"}[mode]

    if seed is not None:
        _seed_everything(int(seed))

    waveform = _tts.synthesize(
        task=task,
        text=text,
        instruction=params.get("instruction"),
        controls=_controls_for_mode(mode, params),
        prompt_wav_path=params.get("ref_audio_path"),
        prompt_text=params.get("ref_text"),
        use_spk_emb=bool(params.get("ref_audio_path")) and mode == "tts",
        use_zero_spk_emb=bool(params.get("zero_spk_emb")) or mode in (
            "voice_design", "freeform", "emotion", "dialect", "ip", "basic"),
        cfg=float(params.get("cfg", 2.0)),
        sigma=float(params.get("sigma", 0.25)),
        temperature=float(params.get("temperature", 0.0)),
        max_length=int(params.get("max_length", 24)),
        max_decode_steps=int(params.get("max_decode_steps", 1000)),
    )
    audio = waveform.squeeze(0).float().cpu().numpy()
    return audio, _tts.sample_rate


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
        #（进程被杀即卸载；也不向主服务注册，否则与 supervisor 心跳撞同一
        #  service_id，心跳字段互相覆盖）
        yield
        unload_model()
        return

    return


app = FastAPI(title="Ming-3.0-tts 独立服务", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model_loaded": _tts is not None,
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/model/load")
async def model_load():
    def _run():
        with _infer_lock:
            load_model()
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _run)
        return {"success": True}
    except Exception as e:
        logger.error(f"【MingTTS服务】模型加载失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload():
    with _infer_lock:
        unload_model()
    return {"success": True, "message": "已卸载模型"}


@app.get("/model/status")
async def model_status():
    loaded = _tts is not None
    vram_mb = _load_gpu_picker().query_self_vram_mb()
    return {"model_loaded": loaded, "vram_mb": vram_mb, "gpu_id": _gpu_id}


@app.post("/generate")
async def generate(
        text: str = Form(..., description="合成文本（可内联 [Laughter][Cough][Sigh] 等副语言标签）"),
        mode: str = Form(..., description="模式：tts|voice_design|freeform|emotion|dialect|ip|basic"),
        ref_audio_path: str = Form(None, description="参考音频路径（tts 克隆必填）"),
        ref_text: str = Form(None, description="参考音频精确文字稿（tts 克隆必填）"),
        style: str = Form(None, description="音色描述（voice_design 必填）"),
        instruction: str = Form(None, description="自然语言指令（freeform 必填）"),
        emotion: str = Form(None, description="情感值（emotion 必填）"),
        dialect: str = Form(None, description="方言：chuanyu|cantonese（dialect 必填）"),
        ip: str = Form(None, description="内置音色名（ip 必填，如 灵小柔/US_Emma）"),
        speed: str = Form(None, description="语速（basic 可选：慢速|中速|快速）"),
        pitch: str = Form(None, description="音调（basic 可选：低|中|高）"),
        volume: str = Form(None, description="音量（basic 可选：低|中|高）"),
        cfg: float = Form(2.0, description="CFG 引导强度（官方默认 2.0）"),
        sigma: float = Form(0.25, description="噪声强度（官方默认 0.25）"),
        temperature: float = Form(0.0, description="采样温度（官方默认 0.0 贪心）"),
        max_length: int = Form(24, description="分句目标语义长度"),
        max_decode_steps: int = Form(1000, description="单句最大解码步数"),
        seed: int = Form(None, description="随机种子（复现用）"),
):
    """执行一次语音合成：文本 → 44.1kHz WAV。"""
    _t0 = time.time()

    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="text 不能为空")
    mode = mode.strip().lower()
    if mode not in VALID_MODES:
        raise HTTPException(status_code=400, detail=f"无效 mode: {mode}（可选 {VALID_MODES}）")

    params = {k: v for k, v in {
        "ref_audio_path": ref_audio_path, "ref_text": ref_text,
        "style": style, "instruction": instruction, "emotion": emotion,
        "dialect": dialect, "ip": ip, "speed": speed, "pitch": pitch,
        "volume": volume,
    }.items() if v and str(v).strip()}
    # 透传采样参数
    for k in ("cfg", "sigma", "temperature", "max_length", "max_decode_steps"):
        v = locals()[k]
        if v is not None:
            params[k] = v

    # ---- 模式与输入的一致性校验（提前拦截，报错比 500 清晰） ----
    if mode == "tts":
        if not params.get("ref_audio_path") or not params.get("ref_text"):
            raise HTTPException(status_code=400, detail="tts 克隆模式必须同时提供 ref_audio_path 与 ref_text")
        if not os.path.isfile(params["ref_audio_path"]):
            raise HTTPException(status_code=400, detail=f"参考音频不存在: {params['ref_audio_path']}")
    if mode == "voice_design" and not params.get("style"):
        raise HTTPException(status_code=400, detail="voice_design 模式必须提供 style 音色描述")
    if mode == "freeform" and not params.get("instruction"):
        raise HTTPException(status_code=400, detail="freeform 模式必须提供 instruction 指令")
    if mode == "emotion":
        if params.get("emotion") not in EMOTION_VALUES:
            raise HTTPException(status_code=400, detail=f"无效 emotion（可选 {EMOTION_VALUES}）")
    if mode == "dialect":
        if params.get("dialect") not in DIALECT_VALUES:
            raise HTTPException(status_code=400, detail=f"无效 dialect（可选 {sorted(DIALECT_VALUES)}）")
    if mode == "ip" and not params.get("ip"):
        raise HTTPException(status_code=400, detail="ip 模式必须提供 ip 内置音色名")
    if mode == "basic" and not any(params.get(k) for k in ("speed", "pitch", "volume")):
        raise HTTPException(status_code=400, detail="basic 模式至少提供 speed/pitch/volume 之一")
    if not 0 < cfg <= 20:
        raise HTTPException(status_code=400, detail=f"无效的 cfg: {cfg}（0-20）")

    logger.info(f"【MingTTS请求】mode={mode} | seed={seed} | "
                f"ref={'有' if params.get('ref_audio_path') else '无'} | text={text[:60]}")

    try:
        loop = asyncio.get_running_loop()

        def _run():
            with _infer_lock:
                return _generate_sync(mode, text.strip(), params, seed)

        audio, sr = await loop.run_in_executor(None, _run)
        _t_gen_end = time.time()

        # 保存为 WAV（44.1kHz，模型原生输出）
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/mingtts_{timestamp}.wav"
        sf.write(output_path, audio, sr)

        duration = len(audio) / sr
        logger.info(f"【MingTTS生成】完成 | 时长 {duration:.2f}s | "
                    f"生成耗时 {_t_gen_end - _t0:.1f}s | 输出 {output_path}")

        return JSONResponse({
            "success": True,
            "audio_path": output_path,
            "duration": round(duration, 2),
            "sample_rate": sr,
            "mode": mode,
            "elapsed_s": round(_t_gen_end - _t0, 2),
        })

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"【MingTTS生成】失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        #（本服务跑在独立 venv，supervisor 用 MINGTTS_VENV 解释器拉起）
        host = os.environ.get("MINGTTS_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【MingTTS worker】启动 | {host}:{port}")
        uvicorn.run(app, host=host, port=port)
    else:
        # ============================================================================
        # 子进程隔离改造（fcosyvoice 模式）：
        #   默认入口 = supervisor（8323 不变，不碰 CUDA，~0 显存），
        #              懒加载时选卡 + spawn worker（动态端口），
        #              空闲超时杀 worker——CUDA 上下文随进程彻底归零。
        # ============================================================================
        import importlib.util
        _sup_spec = importlib.util.spec_from_file_location(
            "service_supervisor",
            os.path.join(PROJECT_ROOT, "backend", "core", "service_supervisor.py"))
        _sup = importlib.util.module_from_spec(_sup_spec)
        _sup_spec.loader.exec_module(_sup)

        _ming_venv = os.environ.get(
            "MINGTTS_VENV", os.path.join(PROJECT_ROOT, "envs", "Ming-3.0-tts", ".venv"))
        worker = _sup.WorkerProc(
            service_name="mingtts",
            script_path=os.path.abspath(__file__),
            needed_mb=NEEDED_MB,
            logger=logger,
            python_bin=os.path.join(_ming_venv, "bin", "python"),
        )
        supervisor_app = _sup.build_supervisor_app(
            worker,
            proxy_paths=["/generate"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("MINGTTS_PORT", "8323"))
        host = os.environ.get("MINGTTS_HOST", "127.0.0.1")
        port = int(os.environ.get("MINGTTS_PORT", "8323"))
        logger.info(f"【MingTTS supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
