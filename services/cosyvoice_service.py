#!/usr/bin/env python3
"""
CosyVoice 独立服务
使用 transformers 4.51.3，运行在独立端口上
启动方式: nohup python cosyvoice_service.py > logs/services/cosyvoice.log.stdout 2>&1 &

日志文件: logs/services/cosyvoice.log
"""

import sys
import os

# 在导入任何模块之前，设置 transformers 4.x 路径
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

TRANSFORMERS4_PATH = os.path.join(PROJECT_ROOT, "lib", "transformers4")
sys.path.insert(0, TRANSFORMERS4_PATH)

import time
import traceback
import tempfile
import asyncio
import torch
import soundfile as sf
import uvicorn
from fastapi import FastAPI, Form, HTTPException, UploadFile, File
from contextlib import asynccontextmanager
from typing import Optional
import logging

# ========== 日志配置（统一走 backend.logger_config）==========
# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "cosyvoice_service",
    os.path.join(SERVICES_LOG_DIR, 'cosyvoice.log'),
)

# 添加 CosyVoice 算法路径
ALGORITHMS_PATH = os.path.join(PROJECT_ROOT, "algorithms", "CosyVoice")
if ALGORITHMS_PATH not in sys.path:
    sys.path.insert(0, ALGORITHMS_PATH)

# 添加 CosyVoice 依赖路径
COSYVOICE_DEPS = [
    os.path.join(ALGORITHMS_PATH, "third_party", "Matcha-TTS"),
]
for dep_path in COSYVOICE_DEPS:
    if dep_path not in sys.path:
        sys.path.insert(0, dep_path)

# 延迟导入 CosyVoice 相关模块
cosyvoice = None
CosyVoice = None

# 全局变量
last_used_time = None  # 最后使用时间
_gpu_id = None  # 当前服务使用的 GPU ID（每次加载模型时可能重新选卡）
_main_service_url = None  # 主服务地址，用于 OOM 驱逐

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))  # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))  # 心跳间隔秒


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    global _gpu_id, _main_service_url

    logger.info("=" * 60)
    logger.info("【CosyVoice服务】启动中...")
    logger.info("【日志文件】logs/services/cosyvoice.log")
    logger.info(f"【空闲超时】{IDLE_TIMEOUT}s | 【心跳间隔】{HEARTBEAT_INTERVAL}s")
    logger.info("=" * 60)

    # 获取 GPU ID
    _gpu_id = os.environ.get("GPU_ID", "0")
    # 主服务地址
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    # app 仅在 worker 模式下运行（supervisor 模式跑 supervisor_app，见文件尾）。
    # 注册/心跳/空闲卸载全由 supervisor 负责：进程被杀即卸载；也不向主服务
    # 注册，否则与 supervisor 心跳撞同一 service_id，字段互相覆盖。
    yield
    unload_model()

    logger.info("【CosyVoice服务】已停止")


app = FastAPI(title="CosyVoice 独立服务", lifespan=lifespan)

# 全局模型
model = None

# 模型路径：优先使用环境变量 MODELS_DIR，否则使用相对于脚本的路径
MODELS_DIR = os.environ.get("MODELS_DIR", os.path.join(PROJECT_ROOT, "models"))
if not os.path.isabs(MODELS_DIR):
    MODELS_DIR = os.path.join(PROJECT_ROOT, MODELS_DIR)
MODEL_PATH = os.path.join(MODELS_DIR, "CosyVoice")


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
            json={"gpu_id": _gpu_id, "exclude_service": "cosyvoice", "needed_mb": needed_mb},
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
    """加载 CosyVoice 模型，带重试机制，OOM 时换卡重试再请求主服务驱逐"""
    global model, _gpu_id
    if model is not None:
        _touch_last_used()
        return

    # 延迟导入 - 使用 AutoModel 自动检测模型类型
    from cosyvoice.cli.cosyvoice import AutoModel

    logger.info(f"【模型加载】路径: {MODEL_PATH}")
    start_time = time.time()

    # 模型名称
    model_name = "Fun-CosyVoice3-0.5B"
    local_model_path = os.path.join(MODEL_PATH, model_name)

    # 判断使用本地路径还是 ModelScope repo_id
    if os.path.exists(local_model_path):
        model_path = local_model_path
        logger.info(f"【模型加载】使用本地模型: {model_path}")
    else:
        # 使用 ModelScope repo_id 格式
        model_path = f"FunAudioLLM/{model_name}-2512"
        logger.info(f"【模型加载】本地模型不存在，使用 ModelScope: {model_path}")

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
                new_gpu = ensure_gpu_for_load("cosyvoice", 3000, exclude=failed_gpus)
                if new_gpu is None:
                    raise RuntimeError("所有候选 GPU 显存不足（≥3000MB），无法加载模型")
                _gpu_id = str(new_gpu)

            # 在加载前清理显存
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                torch.cuda.synchronize()
                logger.info(f"【模型加载】已清理GPU缓存，尝试 {attempt + 1}/{max_retries}")

            # 使用 AutoModel 自动检测模型类型 (CosyVoice/CosyVoice2/CosyVoice3)
            model = AutoModel(model_dir=model_path)
            _touch_last_used()

            duration = time.time() - start_time
            logger.info(f"【模型加载】完成 | 模型类型: {model.__class__.__name__} | GPU: {_gpu_id} | 耗时: {duration:.2f}s")
            return

        except RuntimeError as e:
            failed_gpus.add(_gpu_id and int(_gpu_id))
            if ("CUDA" in str(e) or "out of memory" in str(e).lower()) and attempt < max_retries - 1:
                logger.warning(f"【模型加载】GPU OOM，尝试驱逐其他模型后换卡重试... ({attempt + 1}/{max_retries})")
                # 请求主服务驱逐同 GPU 上其他模型
                _request_eviction_from_main_service(needed_mb=3000)
                time.sleep(3)
            else:
                logger.error(f"【模型加载】失败: {str(e)}")
                raise

    raise RuntimeError(f"模型加载失败，已重试 {max_retries} 次")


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
        "service_id": "cosyvoice",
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
    mode: str = Form("zero_shot"),
    prompt_text: Optional[str] = Form(None),
    instruct_text: Optional[str] = Form(None),
    prompt_wav_path: Optional[str] = Form(None),
    speed: float = Form(1.0),
    output_format: str = Form("url")
):
    """CosyVoice TTS 合成"""
    import time as _time
    _t0 = _time.time()
    start_time = time.time()
    logger.info(f"【TTS请求】模式: {mode} | 文本: {text[:50]}...")

    try:
        # 模型加载移入 try 块：加载失败（CUDA OOM / 路径不存在 / 初始化异常）
        # 时也能被下方统一错误处理捕获并记录堆栈，而非仅返回通用 500 缺关键日志。
        load_model()
        _t_after_load = _time.time()
        _load_dur = _t_after_load - _t0  # 模型加载耗时（已加载时应≈0）
        _touch_last_used()

        # 同步推理整体丢线程池，避免阻塞事件循环导致并发请求被串行化。
        # 选分支 + 消费 generator（真正耗时在 list() 迭代）都在线程池完成。
        def _sync_infer():
            # set_device 是线程局部状态：工作线程默认设备是 cuda:0，
            # 必须先对齐到选卡线程选中的卡，否则新建张量落错卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            if mode == "zero_shot":
                if not prompt_wav_path or not os.path.exists(prompt_wav_path):
                    raise HTTPException(status_code=400, detail="zero_shot模式需要提供有效的参考音频路径")
                logger.info(f"【Zero-shot】参考音频: {prompt_wav_path} | 参考文本: {prompt_text or '无'}")
                if prompt_text:
                    formatted_prompt = f"You are a helpful assistant.<|endofprompt|>{prompt_text}"
                    model_output = model.inference_zero_shot(text, formatted_prompt, prompt_wav_path, stream=False, speed=speed)
                else:
                    formatted_text = f"You are a helpful assistant.<|endofprompt|>{text}"
                    model_output = model.inference_cross_lingual(formatted_text, prompt_wav_path, stream=False, speed=speed)
            elif mode == "instruct":
                if not instruct_text:
                    raise HTTPException(status_code=400, detail="instruct模式需要提供instruct_text指令文本")
                if not prompt_wav_path or not os.path.exists(prompt_wav_path):
                    raise HTTPException(status_code=400, detail="instruct模式需要提供有效的参考音频路径")
                formatted_instruct = f"You are a helpful assistant.{instruct_text}<|endofprompt|>"
                logger.info(f"【Instruct模式】指令: {formatted_instruct}")
                model_output = model.inference_instruct2(text, formatted_instruct, prompt_wav_path, stream=False, speed=speed)
            else:
                raise HTTPException(status_code=400, detail=f"不支持的模式: {mode}")
            # 处理 generator 输出（CosyVoice 推理调用返回 generator，真正耗时在迭代消费时）
            return list(model_output)

        loop = asyncio.get_running_loop()
        _t_gen_start = _time.time()
        try:
            output_list = await loop.run_in_executor(None, _sync_infer)
        except HTTPException:
            raise
        _t_gen_end = _time.time()
        _gen_dur = _t_gen_end - _t_gen_start  # 推理耗时（核心耗时，含 generator 消费）
        if not output_list:
            raise HTTPException(status_code=500, detail="模型未返回音频数据")

        # 获取第一个输出结果
        first_output = output_list[0]
        sr = 22050
        audio_data = first_output['tts_speech'].numpy().squeeze()

        # 保存临时文件
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/cosyvoice_{timestamp}.wav"
        sf.write(output_path, audio_data, samplerate=sr)
        _t_save_end = _time.time()

        logger.info(
            f"【音频保存】路径: {output_path} | 耗时分解: 加载={_load_dur:.2f}s 推理={_gen_dur:.2f}s "
            f"保存={(_t_save_end - _t_gen_end):.2f}s 总={(_t_save_end - _t0):.2f}s"
        )

        duration = time.time() - start_time
        logger.info(f"【TTS完成】音频路径: {output_path} | 耗时: {duration:.2f}s")

        # 清理显存
        if torch.cuda.is_available():
            del first_output
            del output_list
            torch.cuda.empty_cache()

        # 返回音频文件路径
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
        host = os.environ.get("COSYVOICE_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【cosyvoice worker】启动 | {host}:{port}")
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
            service_name="cosyvoice",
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
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("COSYVOICE_PORT", "8301"))
        host = os.environ.get("COSYVOICE_HOST", "127.0.0.1")
        port = int(os.environ.get("COSYVOICE_PORT", "8301"))
        logger.info(f"【cosyvoice supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
