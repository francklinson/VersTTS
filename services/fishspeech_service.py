#!/usr/bin/env python3
"""
Fish-Speech 独立服务
运行在独立端口 8005 上
启动方式: nohup python fishspeech_service.py > logs/services/fishspeech.log.stdout 2>&1 &

Fish-Speech 是基于 Dual-AR 架构的多语言 TTS 模型，支持 80+ 种语言。
日志文件: logs/services/fishspeech.log
"""

import sys
import os

# 优化CUDA显存分配，减少碎片
os.environ["PYTORCH_CUDA_ALLOC_CONF"] = "expandable_segments:True"

import time
import traceback
import asyncio
import threading
import torch
import numpy as np
import soundfile as sf
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from contextlib import asynccontextmanager
from typing import Optional
import logging

# ========== 日志配置（统一走 backend.logger_config）==========
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "fishspeech_service",
    os.path.join(SERVICES_LOG_DIR, 'fishspeech.log'),
)

# ========== 路径配置 ==========
ALGORITHMS_PATH = os.path.join(PROJECT_ROOT, "algorithms", "Fish-Speech")
FISHSPEECH_MODULE = os.path.join(ALGORITHMS_PATH, "fish_speech")

# 添加 Fish-Speech 到 sys.path
for p in [ALGORITHMS_PATH, FISHSPEECH_MODULE]:
    if p not in sys.path:
        sys.path.insert(0, p)

# Fish-Speech 部分依赖（vq-pytorch/rotary/dac/silero-vad 等）
# 若未装入 .venv，则从项目内 lib/fishspeech_deps 加载
fishspeech_deps = os.path.join(PROJECT_ROOT, 'lib', 'fishspeech_deps')
if os.path.isdir(fishspeech_deps) and fishspeech_deps not in sys.path:
    sys.path.append(fishspeech_deps)

# 模型路径
MODELS_DIR = os.environ.get("MODELS_DIR", os.path.join(PROJECT_ROOT, "models"))
if not os.path.isabs(MODELS_DIR):
    MODELS_DIR = os.path.join(PROJECT_ROOT, MODELS_DIR)
MODEL_PATH = os.path.join(MODELS_DIR, "Fish-Speech")

# ========== 配置 ==========
PORT = int(os.environ.get("FISHSPEECH_PORT", "8005"))
# GPU_ID 与其它子服务一致，由 start_server.sh 通过 GPU_ID 传入。
# CUDA_VISIBLE_DEVICES 也由 start_server.sh 传入，此处不再覆盖（避免用回退值"0"冲掉正确卡号）。
GPU_ID = os.environ.get("GPU_ID", os.environ.get("FISHSPEECH_GPU", "0"))
HOST = os.environ.get("FISHSPEECH_HOST", "127.0.0.1")
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "300"))
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))
MAIN_SERVICE_URL = os.environ.get("MAIN_SERVICE_URL", "http://127.0.0.1:8000")

# 仅在 CUDA_VISIBLE_DEVICES 未由启动脚本传入时才用 GPU_ID 兜底
if not os.environ.get("CUDA_VISIBLE_DEVICES"):
    os.environ["CUDA_VISIBLE_DEVICES"] = GPU_ID

# 全局状态
model = None
last_used_time = None
# Fish-Speech 的 generate_long 逐 token 生成、内部维护 KV-cache 等状态，
# 多线程并发调用同一模型实例会串台。此锁保护推理临界区，使推理串行。
# 推理仍在线程池执行（见 /tts），避免阻塞事件循环；并发上限受此锁约束。
_infer_lock = threading.Lock()


def load_fishspeech_model():
    """加载 Fish-Speech 模型 (Dual-AR S2 Pro)。

    加载前动态选卡：单模型常驻 ~18GB（权重+KV 缓存），外部进程可能占满
    启动时分配的原卡。选卡成功后同步更新模块级 GPU_ID（心跳上报用）。
    """
    global model, last_used_time, GPU_ID

    logger.info(f"【Fish-Speech服务】开始加载模型...")
    logger.info(f"【Fish-Speech服务】模型路径: {MODEL_PATH}")

    # 动态选卡（懒加载时各卡空闲情况可能已变化）。
    # 门槛按 KV 缓存长度动态估算（16K 实测校准）：
    #   加载完成 torch 分配 15.6GB（权重+DAC 11.4GB + KV缓存 4.6GB）
    #   推理峰值 torch 分配 19.36GB（生成期瞬态 +3.9GB）
    #   非 torch 开销（CUDA 上下文等）+0.5GB，进程峰值 ≈19.9GB
    # 故门槛 = 权重 11.4GB + KV + 瞬态 3.9GB + 开销 0.5GB + 余量 1GB。
    # 若所有卡都达不到，可通过 FISHSPEECH_MAX_SEQ_LEN 进一步下调 KV 缓存。
    _max_seq = int(os.environ.get("FISHSPEECH_MAX_SEQ_LEN", "32768"))
    _kv_mb = int(_max_seq / 32768 * 9216)
    _need_mb = 11264 + _kv_mb + 3840 + 512 + 1024
    if IS_WORKER:
        # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
        # 进程内唯一可见卡即选中卡，不再自行选卡
        GPU_ID = os.environ.get("GPU_ID", "0")
    else:
        from backend.core.gpu_picker import ensure_gpu_for_load
        new_gpu = ensure_gpu_for_load("fishspeech", _need_mb)
        if new_gpu is None:
            logger.error(f"【Fish-Speech服务】所有候选 GPU 显存不足（≥{_need_mb}MB，"
                         f"max_seq_len={_max_seq}），无法加载模型")
            return None
        GPU_ID = str(new_gpu)
    logger.info(f"【Fish-Speech服务】GPU: {GPU_ID}")

    try:
        from fish_speech.models.text2semantic.inference import (
            init_model,
            load_codec_model,
        )

        # 检查模型文件是否存在
        required_files = [
            "model-00001-of-00002.safetensors",
            "model-00002-of-00002.safetensors",
            "model.safetensors.index.json",
            "codec.pth",
            "tokenizer.json",
            "config.json",
        ]

        missing_files = []
        for f in required_files:
            if not os.path.exists(os.path.join(MODEL_PATH, f)):
                missing_files.append(f)

        if missing_files:
            logger.error(f"【Fish-Speech服务】缺少模型文件: {missing_files}")
            logger.error(f"【Fish-Speech服务】请运行以下命令下载模型:")
            logger.error(f"  huggingface-cli download fishaudio/s2-pro --local-dir {MODEL_PATH}")
            return None

        logger.info(f"【Fish-Speech服务】模型文件检查通过")

        # 设置设备和精度
        device = "cuda" if torch.cuda.is_available() else "cpu"
        precision = torch.bfloat16

        logger.info(f"【Fish-Speech服务】加载 Dual-AR 文本→语义模型...")
        t0 = time.time()
        fs_model, decode_one_token = init_model(MODEL_PATH, device, precision)
        logger.info(f"【Fish-Speech服务】Dual-AR 模型加载耗时: {time.time() - t0:.02f}s")

        # 同时必须改写 fs_model.config.max_seq_len 并置 _cache_setup_done：
        # generate() 内部按 config.max_seq_len 二次 setup_caches 且生成期按其
        # 预分配输出张量（inference.py:284），不改写则环境变量被完全绕过
        # （实测 8K/16K 下推理峰值仍顶到 19.36GB 的根因）。
        _max_seq_len = int(os.environ.get("FISHSPEECH_MAX_SEQ_LEN", fs_model.config.max_seq_len))
        fs_model.config.max_seq_len = _max_seq_len
        fs_model._cache_setup_done = True  # 跳过 generate() 内部的二次 setup_caches
        # 初始化 KV 缓存
        # max_seq_len 可由环境变量 FISHSPEECH_MAX_SEQ_LEN 下调（默认取模型配置 32768）：
        # 32K 上下文的 KV 缓存约 9GB，与权重合计常驻 ~18GB，必须独占整卡；下调到
        # 16384 可省约一半缓存，允许与其他常驻小服务共卡（长文本会被截断风险仅在
        # 超长输入时出现，常规 TTS 文本 <1000 token，远低于 16K）。
        _max_seq_len = int(os.environ.get("FISHSPEECH_MAX_SEQ_LEN", fs_model.config.max_seq_len))
        logger.info(f"【Fish-Speech服务】初始化 KV 缓存 (max_seq_len={_max_seq_len})...")
        with torch.device(device):
            fs_model.setup_caches(
                max_batch_size=1,
                max_seq_len=_max_seq_len,
                dtype=next(fs_model.parameters()).dtype,
            )

        # 加载 DAC 编解码器
        logger.info(f"【Fish-Speech服务】加载 DAC 编解码器...")
        codec_path = os.path.join(MODEL_PATH, "codec.pth")
        codec = load_codec_model(codec_path, device, precision)
        logger.info(f"【Fish-Speech服务】DAC 编解码器加载完成, 采样率: {codec.sample_rate}")

        from backend.core.gpu_picker import query_self_vram_mb
        mem_gb = query_self_vram_mb() / 1024
        logger.info(f"【Fish-Speech服务】GPU 显存占用: {mem_gb:.02f} GB")

        model = {
            "model": fs_model,
            "decode_one_token": decode_one_token,
            "codec": codec,
            "device": device,
            "precision": precision,
            "sample_rate": codec.sample_rate,
            "status": "loaded",
        }

        last_used_time = time.time()
        logger.info(f"【Fish-Speech服务】模型加载成功")
        return model

    except ImportError as e:
        logger.error(f"【Fish-Speech服务】导入错误: {e}")
        logger.error(f"【Fish-Speech服务】请确保已安装 Fish-Speech 依赖")
        logger.error(f"【Fish-Speech服务】运行: pip install -e algorithms/Fish-Speech/")
        return None
    except Exception as e:
        logger.error(f"【Fish-Speech服务】模型加载失败: {e}")
        logger.error(traceback.format_exc())
        return None


def text_to_speech(text: str, ref_audio_path: str = None, ref_text: str = None,
                   temperature: float = 0.8, top_p: float = 0.8,
                   top_k: int = 30,
                   repetition_penalty: float = 1.1, output_path: str = None) -> str:
    """
    使用 Fish-Speech 模型进行语音合成

    Args:
        text: 要合成的文本
        ref_audio_path: 参考音频路径（零样本克隆）
        ref_text: 参考音频的对应文本
        temperature: 采样温度
        top_p: nucleus 采样
        top_k: top-k 采样
        repetition_penalty: 重复惩罚
        output_path: 输出音频路径

    Returns:
        输出音频文件路径
    """
    global model, last_used_time

    # set_device 线程局部：本函数在线程池执行，默认设备是 cuda:0，
    # 先对齐到选卡线程选中的卡，否则推理新建张量落错卡
    from backend.core.gpu_picker import apply_picked_device
    apply_picked_device()

    if model is None:
        raise RuntimeError("Fish-Speech 模型未加载")

    fs_model = model["model"]
    decode_one_token = model["decode_one_token"]
    codec = model["codec"]
    device = model["device"]
    sample_rate = model["sample_rate"]

    if output_path is None:
        # 不使用已废弃的不安全 tempfile.mktemp（路径可预测，存在竞态/符号链接攻击风险），
        # 改用 mkstemp 创建唯一临时文件。
        import tempfile
        fd, output_path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)

    logger.info(f"【Fish-Speech服务】开始合成 | 文本: {text[:50]}...")
    logger.info(f"【Fish-Speech服务】参数: temp={temperature}, top_p={top_p}, top_k={top_k}, rep_penalty={repetition_penalty}")

    try:
        from fish_speech.models.text2semantic.inference import (
            generate_long,
            encode_audio,
            decode_to_audio,
        )

        # 如果提供了参考音频，编码为 prompt_tokens
        # 注意：generate_long 内部使用 bool(prompt_tokens) 判断真值，
        # 单个多元素 Tensor 执行 bool() 会抛出 "Boolean value of Tensor with
        # more than one value is ambiguous"，因此这里始终以单元素列表传入，
        # 这样 bool([tensor]) == True，并直接走列表分支。
        prompt_tokens = None
        prompt_text = None
        if ref_audio_path and os.path.exists(ref_audio_path):
            logger.info(f"【Fish-Speech服务】编码参考音频: {ref_audio_path}")
            prompt_tokens = [encode_audio(ref_audio_path, codec, device).cpu()]
            prompt_text = [ref_text if ref_text else ""]
            logger.info(
                f"【Fish-Speech服务】参考音频编码完成, shape: {prompt_tokens[0].shape}"
            )

        # 调用 generate_long 进行 Dual-AR 生成
        logger.info(f"【Fish-Speech服务】开始 Dual-AR 生成...")
        t0 = time.time()
        # 推理开始即刷新空闲时间，避免长时间推理期间空闲检查用旧值误判超时
        # 而并发卸载正在推理的模型。
        last_used_time = time.time()

        generator = generate_long(
            model=fs_model,
            device=device,
            decode_one_token=decode_one_token,
            text=text,
            num_samples=1,
            max_new_tokens=0,
            top_p=top_p,
            top_k=top_k,
            repetition_penalty=repetition_penalty,
            temperature=temperature,
            iterative_prompt=True,
            chunk_length=512,
            prompt_text=prompt_text,
            prompt_tokens=prompt_tokens,
        )

        # 收集所有 sample 响应的 codes
        all_codes = []
        for response in generator:
            if response.action == "sample" and response.codes is not None:
                all_codes.append(response.codes)
                logger.info(f"【Fish-Speech服务】收到片段, codes shape: {response.codes.shape}, 文本: {response.text[:30] if response.text else 'N/A'}...")
            elif response.action == "next":
                break

        if not all_codes:
            raise RuntimeError("Fish-Speech 生成失败：未产生任何音频 tokens")

        # 合并所有片段的 codes
        merged_codes = torch.cat(all_codes, dim=1)
        logger.info(f"【Fish-Speech服务】生成完成, 总 codes shape: {merged_codes.shape}, 耗时: {time.time() - t0:.02f}s")

        # 通过 DAC 解码为音频波形
        logger.info(f"【Fish-Speech服务】DAC 解码音频...")
        audio = decode_to_audio(merged_codes.to(device), codec)
        audio_np = audio.cpu().float().numpy()

        # 保存音频文件
        sf.write(output_path, audio_np, sample_rate)

        last_used_time = time.time()
        duration = len(audio_np) / sample_rate
        logger.info(f"【Fish-Speech服务】合成完成: {output_path}, 时长: {duration:.2f}s")
        return output_path

    except Exception as e:
        logger.error(f"【Fish-Speech服务】合成失败: {e}")
        logger.error(traceback.format_exc())
        raise


# ========== FastAPI 应用 ==========

@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    logger.info(f"【Fish-Speech服务】{'='*60}")
    logger.info(f"【Fish-Speech服务】启动中...")
    logger.info(f"【Fish-Speech服务】端口: {PORT}")
    logger.info(f"【Fish-Speech服务】GPU: {GPU_ID}")
    logger.info(f"【Fish-Speech服务】模型路径: {MODEL_PATH}")
    logger.info("【Fish-Speech服务】日志文件: logs/services/fishspeech.log")
    logger.info(f"【Fish-Speech服务】{'='*60}")

    # app 仅在 worker 模式下运行（supervisor 模式跑 supervisor_app，见文件尾）。
    # 心跳/空闲卸载由 supervisor 负责：进程被杀即卸载。
    # PRELOAD_FISHSPEECH=1 时 worker 自行立即加载（supervisor 侧的
    # PRELOAD 实现走 /model/load，这里是 worker 内的等价路径）。
    if os.environ.get("PRELOAD_FISHSPEECH") == "1":
        logger.info("【Fish-Speech worker】预加载模式，立即加载模型...")
        load_fishspeech_model()
    yield
    # worker 退出由 supervisor 杀进程（= 卸载，CUDA 上下文随进程归零）；
    # 进程存活期间退出前清一遍缓存兜底
    from backend.core.gpu_picker import purge_gpu_caches
    purge_gpu_caches()


app = FastAPI(title="Fish-Speech Service", version="1.0.0", lifespan=lifespan)


@app.get("/health")
async def health():
    """健康检查"""
    global model, last_used_time
    return {
        "status": "ok",
        "service": "fishspeech",
        "model_loaded": model is not None,
        "model_path": MODEL_PATH,
        "gpu": GPU_ID,
        "port": PORT,
        "last_used": last_used_time,
    }


@app.post("/tts")
async def tts(
    text: str = Form(...),
    mode: str = Form("voice_clone"),
    clone_speaker_id: Optional[str] = Form(None),
    reference_text: Optional[str] = Form(None),
    temperature: float = Form(0.8),
    top_p: float = Form(0.8),
    repetition_penalty: float = Form(1.1),
):
    """TTS 语音合成端点"""
    global model

    if model is None:
        # 加载 GB 级模型耗时可达数分钟，同步调用会冻结事件循环，期间 /health、
        # /model/status 等所有异步端点无法响应。故提交到线程池执行，与推理路径一致。
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, load_fishspeech_model)
        if model is None:
            raise HTTPException(status_code=503, detail="Fish-Speech 模型未加载")

    try:
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        output_path = os.path.join(PROJECT_ROOT, "outputs", f"fishspeech_{timestamp}.wav")
        os.makedirs(os.path.dirname(output_path), exist_ok=True)

        # 获取参考音频
        ref_audio_path = None
        ref_text = reference_text
        if clone_speaker_id:
            # 从说话人管理模块获取
            try:
                import sys
                sys.path.insert(0, os.path.join(PROJECT_ROOT, "backend"))
                from services import get_speaker_by_id
                speaker = get_speaker_by_id(clone_speaker_id)
                if speaker:
                    ref_audio_path = speaker.get("audio_path")
                    if not ref_text:
                        ref_text = speaker.get("reference_text")
            except Exception as e:
                logger.warning(f"【Fish-Speech服务】获取说话人失败: {e}")

        # 执行 TTS（同步推理丢线程池避免阻塞事件循环；模型有 KV-cache 状态，
        # 用 _infer_lock 保护使推理串行，避免并发串台）
        loop = asyncio.get_running_loop()
        with _infer_lock:
            output_path = await loop.run_in_executor(
                None,
                lambda: text_to_speech(
                    text=text,
                    ref_audio_path=ref_audio_path,
                    ref_text=ref_text,
                    temperature=temperature,
                    top_p=top_p,
                    repetition_penalty=repetition_penalty,
                    output_path=output_path,
                ),
            )

        return {
            "success": True,
            "audio_path": output_path,
            "audio_url": f"/audio/{os.path.basename(output_path)}",
            "sample_rate": model["sample_rate"] if model else 44100,
            "mode": mode,
        }

    except Exception as e:
        logger.error(f"【Fish-Speech服务】TTS 失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/model/status")
async def model_status():
    """模型状态查询"""
    global model, last_used_time
    from backend.core.gpu_picker import query_self_vram_mb
    return {
        "model_loaded": model is not None,
        "model_path": MODEL_PATH,
        "last_used": last_used_time,
        "idle_seconds": time.time() - last_used_time if last_used_time else None,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_memory": query_self_vram_mb() / 1024,
    }


@app.post("/model/load")
async def model_load():
    """手动加载模型"""
    # 加载耗时可达数分钟，放入线程池避免阻塞事件循环（与 /tts 加载路径一致）
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, load_fishspeech_model)
    return {"status": "loaded" if model is not None else "failed"}


@app.post("/model/unload")
async def model_unload():
    """手动卸载模型"""
    global model
    # 卸载与推理互斥，避免卸载正在推理的模型；empty_cache 同步耗时，放线程池避免阻塞
    def _sync_unload():
        # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
        from backend.core.gpu_picker import apply_picked_device
        apply_picked_device()
        global model
        with _infer_lock:
            model = None
            from backend.core.gpu_picker import purge_gpu_caches
            purge_gpu_caches()
            try:
                if torch.cuda.is_available():
                    torch.cuda.ipc_collect()
            except Exception:
                pass
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _sync_unload)
    return {"status": "unloaded"}


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        host = os.environ.get("FISHSPEECH_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【Fish-Speech worker】启动 | {host}:{port}")
        uvicorn.run(app, host=host, port=port, log_level="info")
    else:
        # ============================================================================
        # 子进程隔离改造（fcosyvoice 模式）：
        #   默认入口 = supervisor（8005 不变，不碰 CUDA，~0 显存），
        #              懒加载时选卡 + spawn worker（动态端口），
        #              空闲超时杀 worker——CUDA 上下文随进程彻底归零。
        #   门槛公式与 load_fishspeech_model 内的一致（KV 缓存按
        #   FISHSPEECH_MAX_SEQ_LEN 动态估算）。
        # ============================================================================
        from backend.core.service_supervisor import WorkerProc, build_supervisor_app

        _max_seq = int(os.environ.get("FISHSPEECH_MAX_SEQ_LEN", "32768"))
        _kv_mb = int(_max_seq / 32768 * 9216)
        worker = WorkerProc(
            service_name="fishspeech",
            script_path=os.path.abspath(__file__),
            needed_mb=11264 + _kv_mb + 3840 + 512 + 1024,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/tts"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", str(PORT))
        logger.info(f"【Fish-Speech supervisor】启动 | {HOST}:{PORT}")
        uvicorn.run(supervisor_app, host=HOST, port=PORT, log_level="info")
