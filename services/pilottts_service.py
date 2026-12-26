#!/usr/bin/env python3
"""
PilotTTS 独立服务
使用 transformers 4.51.3（lib/transformers4），运行在独立端口上

参照 CosyVoice 独立服务模式：
  - sys.path.insert(0, "lib/transformers4") 确保加载正确版本的 transformers
  - 独立进程运行，与主服务通过 HTTP 通信
  - 启动方式: nohup python pilottts_service.py > logs/services/pilottts.log.stdout 2>&1 &

日志文件: logs/services/pilottts.log
"""

import sys
import os

# === 关键：在任何模块导入之前，设置 transformers 4.51.3 路径 ===
# PilotTTS 依赖 transformers>=4.40.0,<=4.52.4，全局 4.57.3 不兼容
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

TRANSFORMERS4_PATH = os.path.join(PROJECT_ROOT, "lib", "transformers4")
sys.path.insert(0, TRANSFORMERS4_PATH)

import time
import traceback
import asyncio
import torch
import torchaudio
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from contextlib import asynccontextmanager
from typing import Optional
import logging

# ========== 日志配置（统一走 backend.logger_config）==========
# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "pilottts_service",
    os.path.join(SERVICES_LOG_DIR, 'pilottts.log'),
)

# ========== 路径初始化 ==========
PILOTTS_DIR = os.path.join(PROJECT_ROOT, "algorithms", "PilotTTS")
PRETRAINED_DIR = os.path.join(PROJECT_ROOT, "models", "PilotTTS")

# 添加 PilotTTS 及其依赖路径
for p in [
    PILOTTS_DIR,
    os.path.join(PILOTTS_DIR, "third_party"),
    os.path.join(PILOTTS_DIR, "third_party", "Matcha-TTS"),
]:
    if p not in sys.path:
        sys.path.insert(0, p)

# 修复 CUDA_VISIBLE_DEVICES 空字符串问题
if os.environ.get("CUDA_VISIBLE_DEVICES", "").strip() == "":
    if "CUDA_VISIBLE_DEVICES" in os.environ:
        del os.environ["CUDA_VISIBLE_DEVICES"]

# ========== 全局引擎缓存 ==========
_engines = {}  # {"base": (engine, config, device), "instruct": (engine, config, device)}

last_used_time = None  # 最后使用时间
_gpu_id = None  # 当前服务使用的 GPU ID
_main_service_url = None  # 主服务地址，用于 OOM 驱逐

# 推理/加载互斥锁：保护 _engines 与显存操作，防止空闲卸载与推理/加载竞态
import threading
_infer_lock = threading.Lock()

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))  # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))  # 心跳间隔秒

# 支持的情感标签
EMOTION_LABELS = [
    "happy", "sad", "angry", "surprise", "fear", "disgust",
    "serious", "concern", "blue", "disdain", "neutral", "psychology", "unknown"
]


def _load_engine(model_type: str):
    global _gpu_id
    """加载 PilotTTS 引擎，带重试机制（线程安全：与推理/卸载互斥）"""
    # 快速路径：已加载直接返回（持锁避免与卸载竞态）
    with _infer_lock:
        if model_type in _engines:
            _touch_last_used()
            return _engines[model_type]

    # 显存限制：base ↔ instruct 互斥加载
    other_type = "instruct" if model_type == "base" else "base"
    with _infer_lock:
        if other_type in _engines:
            logger.info(f"【引擎加载】显存限制，释放 {other_type} 模型以加载 {model_type}")
            del _engines[other_type]
            from backend.core.gpu_picker import purge_gpu_caches
            purge_gpu_caches()

    import yaml
    from pilot_voice.engine import InferenceEngine

    if model_type == "instruct":
        config_path = os.path.join(PILOTTS_DIR, "configs", "infer_pilot_tts_instruct.yaml")
        checkpoint = os.path.join(PRETRAINED_DIR, "pilot_tts_instruct.pt")
    else:
        config_path = os.path.join(PILOTTS_DIR, "configs", "infer_pilot_tts.yaml")
        checkpoint = os.path.join(PRETRAINED_DIR, "pilot_tts.pt")

    if not os.path.exists(checkpoint):
        raise FileNotFoundError(f"PilotTTS 模型文件不存在: {checkpoint}")

    with open(config_path) as f:
        config = yaml.safe_load(f)
    config["checkpoint_path"] = checkpoint

    # 修正模型路径为绝对路径
    for key in ["model", "vocoder"]:
        if key in config and isinstance(config[key], dict):
            for subkey in config[key]:
                val = config[key][subkey]
                if isinstance(val, str) and val.startswith("pretrained_models/"):
                    abs_path = os.path.join(PRETRAINED_DIR, val.replace("pretrained_models/", ""))
                    if os.path.exists(abs_path):
                        config[key][subkey] = abs_path

    # 修正 tokenizer 路径
    tokenizer_path = config.get("tokenizer", {}).get("path", "")
    if tokenizer_path and not os.path.isabs(tokenizer_path):
        abs_tokenizer = os.path.join(PILOTTS_DIR, tokenizer_path)
        if os.path.exists(abs_tokenizer):
            config["tokenizer"]["path"] = abs_tokenizer

    # 修正 campplus 路径
    campplus_path = config.get("spk_embedding", {}).get("campplus_path", "")
    if campplus_path and not os.path.isabs(campplus_path):
        if campplus_path.startswith("pretrained_models/"):
            abs_campplus = os.path.join(PRETRAINED_DIR, campplus_path.replace("pretrained_models/", ""))
        else:
            abs_campplus = os.path.join(PILOTTS_DIR, campplus_path)
        if os.path.exists(abs_campplus):
            config["spk_embedding"]["campplus_path"] = abs_campplus

    # 加载模型（带重试，持锁写入 _engines 防止与推理/卸载竞态）
    # 每次重试前重新选卡（外部进程可能占满原卡），OOM 时再请求驱逐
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
                new_gpu = ensure_gpu_for_load("pilottts", 3000, exclude=failed_gpus)
                if new_gpu is None:
                    raise RuntimeError("所有候选 GPU 显存不足（≥3000MB），无法加载模型")
                _gpu_id = str(new_gpu)

            device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                torch.cuda.synchronize()
                logger.info(f"【引擎加载】尝试 {attempt + 1}/{max_retries} | 类型: {model_type}")

            start_time = time.time()
            engine = InferenceEngine(config, device)
            duration = time.time() - start_time

            with _infer_lock:
                _engines[model_type] = (engine, config, device)
                _touch_last_used()
            from backend.core.gpu_picker import query_self_vram_mb
            gpu_mem = query_self_vram_mb() / 1024
            logger.info(f"【引擎加载】成功 | 类型: {model_type} | GPU: {_gpu_id} | 耗时: {duration:.2f}s | 显存: {gpu_mem:.2f}GB")
            return _engines[model_type]

        except RuntimeError as e:
            failed_gpus.add(int(_gpu_id))
            if ("CUDA" in str(e) or "out of memory" in str(e).lower()) and attempt < max_retries - 1:
                logger.warning(f"【引擎加载】GPU OOM，尝试驱逐其他模型后换卡重试... ({attempt + 1}/{max_retries})")
                _request_eviction_from_main_service(needed_mb=3000)
                time.sleep(3)
            else:
                logger.error(f"【引擎加载】失败: {str(e)}")
                raise

    raise RuntimeError(f"模型加载失败，已重试 {max_retries} 次")


def _get_engine_for_mode(mode: str):
    """根据合成模式确定使用的模型类型"""
    if mode in ["emotion", "dialect", "paralanguage"]:
        return "instruct"
    return "base"


def unload_all_models():
    """卸载所有模型，释放显存（线程安全：与推理/加载互斥）"""
    global last_used_time
    with _infer_lock:
        # 早退陷阱修复：无模型也执行缓存清扫（僵尸缓存自愈）
        from backend.core.gpu_picker import purge_gpu_caches
        if not _engines:
            purge_gpu_caches()
            return
        logger.info(f"【模型卸载】正在卸载所有模型 (当前: {list(_engines.keys())})...")
        _engines.clear()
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
            json={"gpu_id": _gpu_id, "exclude_service": "pilottts", "needed_mb": needed_mb},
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


# ========== FastAPI 应用 ==========

@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    global _gpu_id, _main_service_url

    logger.info("=" * 60)
    logger.info("【PilotTTS服务】启动中...")
    logger.info("【日志文件】logs/services/pilottts.log")
    logger.info(f"【transformers版本】{TRANSFORMERS4_PATH}")
    logger.info(f"【空闲超时】{IDLE_TIMEOUT}s | 【心跳间隔】{HEARTBEAT_INTERVAL}s")
    logger.info("=" * 60)

    # 获取 GPU ID
    _gpu_id = os.environ.get("GPU_ID", "0")
    # 主服务地址
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    if IS_WORKER:
        # worker 模式：注册/心跳/空闲卸载全由 supervisor 负责
        #（进程被杀即卸载；也不向主服务注册，否则与 supervisor 心跳
        #  撞同一 service_id，心跳字段互相覆盖）
        yield
        unload_all_models()
        return

    # 注册到主服务
    return


app = FastAPI(title="PilotTTS 独立服务", lifespan=lifespan)


@app.get("/health")
async def health():
    """健康检查"""
    return {
        "status": "ok",
        "base_loaded": "base" in _engines,
        "instruct_loaded": "instruct" in _engines,
        "model_loaded": len(_engines) > 0,
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/model/load")
async def model_load(model_type: str = Form(...)):
    """手动加载模型"""
    if model_type not in ("base", "instruct"):
        raise HTTPException(status_code=400, detail=f"不支持的模型类型: {model_type}，支持: base, instruct")
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, lambda: _load_engine(model_type))
    return {"success": True, "model_type": model_type}


@app.post("/model/unload")
async def model_unload():
    """手动卸载模型，释放显存"""
    if not _engines:
        return {"success": True, "message": "模型未加载"}
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, lambda: unload_all_models())
    return {"success": True, "message": "模型已卸载"}


@app.get("/model/status")
async def model_status():
    """获取模型状态"""
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    idle_seconds = time.time() - last_used_time if last_used_time else None
    return {
        "service_id": "pilottts",
        "base_loaded": "base" in _engines,
        "instruct_loaded": "instruct" in _engines,
        "vram_used_mb": vram_mb,
        "last_used_time": last_used_time,
        "idle_seconds": int(idle_seconds) if idle_seconds is not None else None,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/tts")
async def tts(
    text: str = Form(...),
    mode: str = Form("voice_clone"),
    ref_path: str = Form(...),
    emotion: Optional[str] = Form(None),
    language: str = Form("zh"),
):
    """
    PilotTTS 语音合成

    支持模式:
    - voice_clone: 零样本声音克隆（基础模型）
    - emotion: 情感合成（指令模型）
    - dialect: 方言合成（指令模型）
    - paralanguage: 副语言合成（指令模型）
    """
    import time as _time
    _t0 = _time.time()
    start_time = time.time()
    logger.info(f"【TTS请求】模式: {mode} | 文本: {text[:80]}... | 参考音频: {ref_path}")

    try:
        # 参数验证
        if not text or not text.strip():
            raise HTTPException(status_code=400, detail="文本不能为空")

        if not ref_path or not os.path.exists(ref_path):
            raise HTTPException(status_code=400, detail=f"参考音频不存在: {ref_path}")

        if mode == "emotion" and emotion and emotion not in EMOTION_LABELS:
            raise HTTPException(status_code=400, detail=f"不支持的情感标签: {emotion}")

        # 确定模型类型并加载
        model_type = _get_engine_for_mode(mode)
        logger.info(f"【TTS】加载引擎: {model_type}")
        _t_load_start = _time.time()

        # 构建合成文本
        synth_text = text
        if mode == "emotion" and emotion:
            synth_text = f"<|{emotion}|>{text}<|/{emotion}|>"
            logger.info(f"【TTS】情感标签: {emotion}")

        if mode == "dialect" and language == "zh":
            language = "zh-henan"
            logger.info(f"【TTS】方言默认为河南话")

        # 模型加载 + 同步推理均丢线程池，避免阻塞事件循环导致并发请求被串行化；
        # 加载与推理在同一执行器临界区内，防止空闲卸载与推理竞态。
        gen_start = time.time()
        loop = asyncio.get_running_loop()

        def _load_and_synthesize():
            # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            engine, config, device = _load_engine(model_type)
            _touch_last_used()
            return engine, config, engine.synthesize(ref_path, synth_text, language=language)

        engine, config, (codes, speech) = await loop.run_in_executor(
            None, _load_and_synthesize
        )
        _t_after_load = _time.time()
        _load_dur = _t_after_load - _t_load_start  # 模型加载耗时（已加载时应≈0）
        _t_gen_end = time.time()
        gen_duration = _t_gen_end - gen_start
        logger.info(f"【TTS】生成完成 | 耗时: {gen_duration:.3f}s")

        # 获取采样率
        sample_rate = config.get("vocoder", {}).get("sample_rate", 24000)

        # 保存临时文件
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/pilottts_{timestamp}.wav"
        torchaudio.save(output_path, speech.cpu(), sample_rate=sample_rate)
        _t_save_end = _time.time()
        logger.info(
            f"【音频保存】路径: {output_path} | 耗时分解: 加载={_load_dur:.2f}s 推理={gen_duration:.2f}s "
            f"保存={(_t_save_end - _t_gen_end):.2f}s 总={(_t_save_end - _t0):.2f}s"
        )

        # 清理显存
        del speech, codes
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

        total_duration = time.time() - start_time
        logger.info(f"【TTS完成】音频: {output_path} | 总耗时: {total_duration:.3f}s")

        return {
            "success": True,
            "audio_path": output_path,
            "sample_rate": sample_rate,
        }

    except HTTPException:
        raise
    except Exception as e:
        total_duration = time.time() - start_time
        logger.error(f"【TTS错误】异常类型: {type(e).__name__} | 错误: {str(e)} | 耗时: {total_duration:.3f}s")
        logger.error(f"【错误堆栈】\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {str(e)}")


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        host = os.environ.get("PILOTTS_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【pilottts worker】启动 | {host}:{port}")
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
            service_name="pilottts",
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
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("PILOTTS_PORT", "8302"))
        host = os.environ.get("PILOTTS_HOST", "127.0.0.1")
        port = int(os.environ.get("PILOTTS_PORT", "8302"))
        logger.info(f"【pilottts supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
