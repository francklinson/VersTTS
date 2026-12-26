#!/usr/bin/env python3
"""Breeze TTS 2 独立微服务（端口 8317）。

BreezeBlue Breeze TTS 2：1B llama backbone + 16 codebook 音频头 + mimi codec
（24kHz/12.5Hz），Artificial Analysis TTS 天梯榜开源权重第一。四种模板：
  tts_plain        纯文本合成（无参考、无指令）
  voice_design     音色设计（自然语言描述凭空创造音色，建议 cfg_scale=4）
  voice_clone      语音克隆（参考音频 + 精确文字稿）
  voice_direction  克隆 + 指令控制（参考音频基础上用指令控制语气语速，建议 cfg_scale=4）

模型文件（本地，离线加载）：
  models/Breeze-TTS/Breeze-TTS-2/           7.2GB 权重（含 audio_tokenizer/）
  models/Breeze-TTS/breeze-tts/             推理代码（breeze_infer + models 包）
  lib/breeze_deps/                          qwen-tts 0.1.1 及其运行时依赖

依赖：主 .venv（torch 2.8.0+cu128，低于官方要求的 2.9.1 但 eager 推理已验证
正常）。运行时 HF_HUB_OFFLINE=1，eager 模式峰值显存 ~7.4GB。
"""

import os
import sys
import gc
import time
import threading
import asyncio
from contextlib import asynccontextmanager

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

os.chdir(PROJECT_ROOT)

# ~/.triton/cache 属主 root（历史上被 root 进程创建），tplink 无写权限会导致
# triton 首次编译 kernel 时 PermissionError → /generate 500。与其他服务一致，
# 重定向到项目内共享缓存目录。
os.environ.setdefault(
    "TRITON_CACHE_DIR",
    os.path.join(PROJECT_ROOT, "models", "torch_cache", "triton"),
)

# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv

# ---------- sys.path 顺序（防遮蔽，最关键的坑） ----------
# breeze-tts 仓库根有自己的 `models` 包（models/breeze.py 等），与项目权重目录
# models/ 同名。仓库根必须插在 sys.path 最前，否则 from models.breeze import ...
# 会撞上项目的权重目录（无 __init__.py 时行为取决于顺序，必须钉死）。
BREEZE_SRC = os.path.join(PROJECT_ROOT, "models", "Breeze-TTS", "breeze-tts")
BREEZE_DEPS = os.path.join(PROJECT_ROOT, "lib", "breeze_deps")
sys.path.insert(0, BREEZE_SRC)
sys.path.insert(0, BREEZE_DEPS)

from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR  # noqa: E402

SERVICE_NAME = "breeze_service"
logger = setup_service_logger(
    SERVICE_NAME,
    os.path.join(SERVICES_LOG_DIR, 'breeze.log'),
)

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402
import torch  # noqa: E402
from fastapi import FastAPI, Form, HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

# ---------- 模型路径 ----------
BREEZE_CKPT_DIR = os.path.join(PROJECT_ROOT, "models", "Breeze-TTS", "Breeze-TTS-2")

OUTPUT_SR = 24000          # mimi codec 固定 24kHz
NEEDED_MB = 9000           # eager 峰值 7.4GB，选卡门槛留余量
DEFAULT_MAX_NEW_TOKENS = 1500
DEFAULT_MAX_SEQ_LEN = 2048
REPETITION_PENALTY = 1.1

# 全局模型容器（懒加载）
_runtime = None        # FastBreezeStreamingRuntime
_model = None          # BreezeForConditionalGeneration
_tokenizer = None
_audio_tokenizer = None
last_used_time = None
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：避免并发推理显存溢出，且懒加载阻塞时不拖死 /health
_infer_lock = threading.Lock()

# ---------- 空闲超时配置 ----------
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))    # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))

VALID_MODES = ("tts_plain", "voice_design", "voice_clone", "voice_direction")


def _check_model_files():
    """启动期检查权重文件齐备，缺失即拒绝启动。"""
    required = [
        ("模型 config", os.path.join(BREEZE_CKPT_DIR, "config.json")),
        ("权重分片 1", os.path.join(BREEZE_CKPT_DIR, "model-00001-of-00002.safetensors")),
        ("权重分片 2", os.path.join(BREEZE_CKPT_DIR, "model-00002-of-00002.safetensors")),
        ("音频编解码器", os.path.join(BREEZE_CKPT_DIR, "audio_tokenizer", "model.safetensors")),
        ("推理代码 breeze_infer", os.path.join(BREEZE_SRC, "breeze_infer", "runtime.py")),
        ("推理代码 models", os.path.join(BREEZE_SRC, "models", "breeze.py")),
    ]
    missing = [(n, p) for n, p in required if not os.path.isfile(p)]
    if missing:
        for n, p in missing:
            logger.error(f"【Breeze服务】缺失模型文件: {n} -> {p}")
        raise FileNotFoundError(f"Breeze TTS 2 模型文件缺失: {[n for n, _ in missing]}")
    logger.info("【Breeze服务】模型文件检查通过")


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


def load_model():
    """加载 Breeze TTS 2（~7.2GB 权重，首次约 30s）。

    加载前动态选卡：外部进程可能占满启动时分配的原卡。
    OOM 时请求主服务驱逐同卡其他模型后换卡重试（qwen3tts 同款模式）。
    """
    global _runtime, _model, _tokenizer, _audio_tokenizer, _gpu_id
    if _runtime is not None:
        _touch_last_used()
        return

    from breeze_infer.runtime import (
        load_runtime,
        update_generation_config_for_breeze,
    )
    from models.fast_streaming import FastBreezeStreamingRuntime, FastStreamingConfig

    max_retries = 3
    failed_gpus = set()
    for attempt in range(max_retries):
        try:
            if IS_WORKER:
                # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
                # 进程内唯一可见卡即选中卡（本地索引恒为 0），不再自行选卡
                _gpu_id = os.environ.get("GPU_ID", "0")
            else:
                from backend.core.gpu_picker import ensure_gpu_for_load
                new_gpu = ensure_gpu_for_load("breeze", NEEDED_MB, exclude=failed_gpus)
                if new_gpu is None:
                    raise RuntimeError(f"所有候选 GPU 显存不足（≥{NEEDED_MB}MB），无法加载模型")
                _gpu_id = str(new_gpu)

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                torch.cuda.synchronize()
                logger.info(f"【Breeze服务】已清理GPU缓存，尝试 {attempt + 1}/{max_retries}")

            # worker 单卡可见时 cuda 默认设备即选中卡（Breeze load_runtime 的
            # set_device 不接受无索引的 "cuda"，须显式 cuda:0）；
            # supervisor/旧模式用物理卡号经 local_index 映射
            # （多卡可见时 CUDA_VISIBLE_DEVICES 是候选列表）
            if IS_WORKER:
                device = "cuda:0" if torch.cuda.is_available() else "cpu"
            else:
                device = f"cuda:{new_gpu}" if torch.cuda.is_available() else "cpu"
            _t0 = time.time()
            from pathlib import Path
            _tokenizer, _model, _audio_tokenizer = load_runtime(
                Path(BREEZE_CKPT_DIR),
                device=device,
                attn_implementation="eager",
            )
            update_generation_config_for_breeze(_model)

            cfg = FastStreamingConfig(
                max_new_tokens=DEFAULT_MAX_NEW_TOKENS,
                max_seq_len=DEFAULT_MAX_SEQ_LEN,
                repetition_penalty=REPETITION_PENALTY,
            )
            _runtime = FastBreezeStreamingRuntime(
                _model, _audio_tokenizer, cfg, tokenizer=_tokenizer
            )
            _touch_last_used()
            logger.info(f"【Breeze服务】模型就绪 | GPU: {_gpu_id} | 耗时 {time.time() - _t0:.2f}s")
            return

        except RuntimeError as e:
            failed_gpus.add(int(_gpu_id) if _gpu_id is not None else 0)
            if ("CUDA" in str(e) or "out of memory" in str(e).lower()) and attempt < max_retries - 1:
                logger.warning(f"【Breeze服务】GPU OOM，尝试驱逐其他模型后换卡重试... ({attempt + 1}/{max_retries})")
                _request_eviction_from_main_service(needed_mb=NEEDED_MB)
                time.sleep(3)
            else:
                logger.error(f"【Breeze服务】模型加载失败: {str(e)}")
                raise

    raise RuntimeError(f"模型加载失败，已重试 {max_retries} 次")


def unload_model():
    """卸载模型释放显存（空闲超时/主动卸载时调用）。"""
    global _runtime, _model, _tokenizer, _audio_tokenizer
    # 早退陷阱修复：模型为 None 也执行缓存清扫（僵尸缓存自愈）
    from backend.core.gpu_picker import purge_gpu_caches
    if _runtime is None and _model is None:
        purge_gpu_caches()
        return
    logger.info("【Breeze服务】卸载模型，释放显存")
    try:
        del _runtime
        del _model
        del _tokenizer
        del _audio_tokenizer
    except Exception as e:
        logger.warning(f"【Breeze服务】卸载异常（忽略）: {e}")
    _runtime = None
    _model = None
    _tokenizer = None
    _audio_tokenizer = None
    from backend.core.gpu_picker import purge_gpu_caches
    purge_gpu_caches()


def _generate_sync(text: str, mode: str, instruction, ref_audio_path, ref_text,
                   cfg_scale: float, seed):
    """同步执行一次生成（含懒加载），返回 (audio_ndarray, sample_rate)。"""
    from breeze_infer.runtime import set_all_seeds
    from breeze_infer.templates import get_template, prepare_inputs, select_template_name

    load_model()
    _touch_last_used()

    request = {
        "id": "svc-request",
        "text": text,
        "speaker": "S0",
    }
    if instruction:
        request["instruction"] = instruction
    if ref_audio_path:
        request["ref_audio_path"] = ref_audio_path
        request["ref_text"] = ref_text or ""

    template_name = select_template_name(request)
    template = get_template(template_name)
    logger.info(f"【Breeze请求】mode={mode} → 模板 {template_name} | "
                f"cfg={cfg_scale} | seed={seed} | text={text[:50]}")

    if seed is not None:
        set_all_seeds(int(seed))

    inputs = prepare_inputs(
        _tokenizer, _audio_tokenizer, _model, [request], template,
        guidance_scale=float(cfg_scale),
        guidance_scale_ref=None,
        guidance_scale_ins=None,
    )
    chunks = []
    for chunk in _runtime.iter_audio_chunks(inputs, request_id="svc-request", seed=seed):
        chunks.append(chunk.audio)
    audio = np.concatenate(chunks)
    return audio, _runtime.sample_rate


def _request_eviction_from_main_service(needed_mb: int):
    """OOM 时请求主服务驱逐同 GPU 上其他模型"""
    try:
        import requests
        logger.info(f"【OOM驱逐】请求主服务释放 {needed_mb}MB 显存 (GPU: {_gpu_id})")
        resp = requests.post(
            f"{_main_service_url}/services/evict",
            json={"gpu_id": _gpu_id, "exclude_service": "breeze", "needed_mb": needed_mb},
            timeout=30, verify=False,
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

    # app 仅在 worker 模式下运行（supervisor 模式跑 supervisor_app，见文件尾）。
    # 注册/心跳/空闲卸载全由 supervisor 负责：进程被杀即卸载；也不向主服务
    # 注册，否则与 supervisor 心跳撞同一 service_id，字段互相覆盖。
    yield
    unload_model()


app = FastAPI(title="Breeze TTS 2 独立服务", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model_loaded": _runtime is not None,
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
        logger.error(f"【Breeze服务】模型加载失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload():
    with _infer_lock:
        unload_model()
    return {"success": True, "message": "已卸载模型"}


@app.get("/model/status")
async def model_status():
    loaded = _runtime is not None
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    return {"model_loaded": loaded, "vram_mb": vram_mb, "gpu_id": _gpu_id}


@app.post("/generate")
async def generate(
        text: str = Form(..., description="合成文本（可内联 [笑][咳嗽][清嗓子][叹气] 等声音事件标签）"),
        mode: str = Form("tts_plain", description="模式：tts_plain|voice_design|voice_clone|voice_direction"),
        instruction: str = Form(None, description="音色描述或语气指令（voice_design/voice_direction 必填）"),
        ref_audio_path: str = Form(None, description="参考音频路径（voice_clone/voice_direction 必填）"),
        ref_text: str = Form(None, description="参考音频的精确文字稿（voice_clone/voice_direction 必填）"),
        cfg_scale: float = Form(1.0, description="CFG 引导强度（voice_design/voice_direction 建议 4.0）"),
        seed: int = Form(None, description="随机种子（复现用）"),
):
    """执行一次语音合成：文本 → 24kHz WAV。"""
    _t0 = time.time()

    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="text 不能为空")
    if mode not in VALID_MODES:
        raise HTTPException(status_code=400, detail=f"无效 mode: {mode}（可选 {VALID_MODES}）")
    if not 0 < cfg_scale <= 20:
        raise HTTPException(status_code=400, detail=f"无效的 cfg_scale: {cfg_scale}（0-20）")

    # 模式与输入的一致性校验（模板选择由 select_template_name 自动完成，
    # 这里提前拦截给出更清晰的报错）
    has_ref = bool(ref_audio_path and ref_audio_path.strip())
    has_ref_text = bool(ref_text and ref_text.strip())
    has_instruction = bool(instruction and instruction.strip())
    if mode in ("voice_clone", "voice_direction"):
        if not has_ref or not has_ref_text:
            raise HTTPException(
                status_code=400,
                detail=f"{mode} 模式必须同时提供 ref_audio_path 与 ref_text")
        if not os.path.isfile(ref_audio_path):
            raise HTTPException(
                status_code=400, detail=f"参考音频不存在: {ref_audio_path}")
    if mode in ("voice_design", "voice_direction") and not has_instruction:
        raise HTTPException(
            status_code=400, detail=f"{mode} 模式必须提供 instruction")
    if mode in ("tts_plain", "voice_clone") and has_instruction:
        logger.info(f"【Breeze请求】{mode} 模式忽略 instruction 参数")

    logger.info(f"【Breeze请求】mode={mode} | cfg={cfg_scale} | seed={seed} | "
                f"ref={'有' if has_ref else '无'} | text={text[:60]}")

    try:
        loop = asyncio.get_running_loop()

        def _run():
            with _infer_lock:
                return _generate_sync(
                    text.strip(), mode,
                    instruction.strip() if has_instruction else None,
                    ref_audio_path.strip() if has_ref else None,
                    ref_text.strip() if has_ref_text else None,
                    cfg_scale, seed,
                )

        audio, sr = await loop.run_in_executor(None, _run)
        _t_gen_end = time.time()

        # 保存为 WAV（24kHz，模型原生输出）
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/breeze_{timestamp}.wav"
        sf.write(output_path, audio, sr)

        duration = len(audio) / sr
        logger.info(f"【Breeze生成】完成 | 时长 {duration:.2f}s | "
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
        logger.error(f"【Breeze生成】失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# 子进程隔离改造（fcosyvoice 模式）：
#   默认入口 = supervisor（8317，不 import torch，~0 显存），
#              懒加载时选卡 + spawn worker（动态端口 8400+），
#              空闲 900s 杀 worker——CUDA 上下文随进程彻底归零，
#              动态选卡换卡不再叠加上下文。
#   --worker 入口 = 本文件上述全部业务逻辑（现有 FastAPI app 原样），
#              由 supervisor 经 CUDA_VISIBLE_DEVICES=<选中卡> 拉起。
#   IS_WORKER 在文件顶部定义；torch 等重依赖延迟到 worker 内触发。
# ============================================================================
if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        host = os.environ.get("BREEZE_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【Breeze worker】启动 | {host}:{port} | GPU: {_gpu_id}")
        uvicorn.run(app, host=host, port=port)
    else:
        # supervisor：对外端口 8317 不变，业务端点透明转发到 worker
        from backend.core.service_supervisor import WorkerProc, build_supervisor_app

        worker = WorkerProc(
            service_name="breeze",
            script_path=os.path.abspath(__file__),
            needed_mb=NEEDED_MB,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/generate"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("BREEZE_PORT", "8317"))
        host = os.environ.get("BREEZE_HOST", "127.0.0.1")
        port = int(os.environ.get("BREEZE_PORT", "8317"))
        logger.info(f"【Breeze supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
