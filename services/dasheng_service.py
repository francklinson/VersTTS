#!/usr/bin/env python3
"""Dasheng-AudioGen 音频生成独立微服务（端口 8312）。

小米 Dasheng-AudioGen：文本 → 语音/音乐/音效/环境声 统一生成模型。
与 YuE2（只能生成整首"歌"）互补——本模型按场景秒级生成任意类型音频，
包括"叮咚"提示音、敲门声、鸟鸣等短音效（YuE2 做不到的领域）。

推理链路：
  结构化 prompt（<|caption|> 场景 + <|speech|>/<|asr|>/<|sfx|>/<|music|>/<|env|> 可选维度）
  → DiT 去噪（默认 25 步，guidance_scale=5.0）
  → 16kHz 波形

模型文件（本地，离线加载）：
  models/Dasheng-AudioGen/model.safetensors   8.74GB
  models/Dasheng-AudioGen/config.json         + *.py（trust_remote_code 原地加载）

依赖：主 .venv（transformers 4.57.3 + torch 2.8.0+cu128，
官方 README 明确测试过 transformers 4.57 + torch 2.8.0+cu128 组合，
无需独立 venv）。运行时 HF_HUB_OFFLINE=1 + 本地绝对路径。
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
# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv

# trust_remote_code 从模型目录加载 *.py，必须先入 sys.path 才能
# 在 HF_HUB_OFFLINE=1 下解析本地代码
sys.path.insert(0, os.path.join(PROJECT_ROOT, "models", "Dasheng-AudioGen"))

from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR  # noqa: E402

SERVICE_NAME = "dasheng_service"
logger = setup_service_logger(
    SERVICE_NAME,
    os.path.join(SERVICES_LOG_DIR, 'dasheng.log'),
)

import torch  # noqa: E402
import torchaudio  # noqa: E402
from fastapi import FastAPI, Form, HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

# ---------- 模型路径 ----------
DASHENG_MODEL_DIR = os.path.join(PROJECT_ROOT, "models", "Dasheng-AudioGen")

OUTPUT_SR = 16000   # Dasheng-AudioGen 固定 16kHz

# 全局模型容器（懒加载）
_model = None
last_used_time = None
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：避免并发推理显存溢出，且懒加载阻塞时不拖死 /health
_infer_lock = threading.Lock()

# ---------- 空闲超时配置 ----------
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))    # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))


def _check_model_files():
    """启动期检查权重文件齐备，缺失即拒绝启动。"""
    required = [
        ("主模型权重", os.path.join(DASHENG_MODEL_DIR, "model.safetensors")),
        ("模型 config", os.path.join(DASHENG_MODEL_DIR, "config.json")),
        ("远程代码 modeling", os.path.join(DASHENG_MODEL_DIR, "modeling_dasheng_audiogen.py")),
        ("远程代码 configuration", os.path.join(DASHENG_MODEL_DIR, "configuration_dasheng_audiogen.py")),
    ]
    missing = [(n, p) for n, p in required if not os.path.isfile(p)]
    if missing:
        for n, p in missing:
            logger.error(f"【Dasheng服务】缺失模型文件: {n} -> {p}")
        raise FileNotFoundError(f"Dasheng-AudioGen 模型文件缺失: {[n for n, _ in missing]}")
    logger.info("【Dasheng服务】模型文件检查通过")


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


def load_model():
    """加载 Dasheng-AudioGen（~8.7GB 权重，首次约 30-60s）。

    加载前动态选卡：外部进程可能占满启动时分配的原卡。
    """
    global _model, _gpu_id
    if _model is not None:
        _touch_last_used()
        return

    if IS_WORKER:
        # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
        # 进程内唯一可见卡即选中卡，不再自行选卡
        _gpu_id = os.environ.get("GPU_ID", "0")
    else:
        # 动态选卡（懒加载时各卡空闲情况可能已变化；~8.7GB 权重）
        from backend.core.gpu_picker import ensure_gpu_for_load
        new_gpu = ensure_gpu_for_load("dasheng", 10000)
        if new_gpu is None:
            raise RuntimeError("所有候选 GPU 显存不足（≥10000MB），无法加载模型")
        _gpu_id = str(new_gpu)

    device = "cuda" if torch.cuda.is_available() else "cpu"
    from transformers import AutoModel
    logger.info(f"【Dasheng服务】正在加载模型到 {device}...")
    _t0 = time.time()
    _model = AutoModel.from_pretrained(
        DASHENG_MODEL_DIR, trust_remote_code=True,
    ).to(device).eval()
    _touch_last_used()
    logger.info(f"【Dasheng服务】模型就绪 | GPU: {_gpu_id} | 耗时 {time.time() - _t0:.2f}s")


def unload_model():
    """卸载模型释放显存（空闲超时/主动卸载时调用）。"""
    global _model
    # 早退陷阱修复：模型为 None 也执行缓存清扫（僵尸缓存自愈）
    from backend.core.gpu_picker import purge_gpu_caches
    if _model is None:
        purge_gpu_caches()
        return
    logger.info("【Dasheng服务】卸载模型，释放显存")
    try:
        del _model
    except Exception as e:
        logger.warning(f"【Dasheng服务】卸载异常（忽略）: {e}")
    _model = None
    from backend.core.gpu_picker import purge_gpu_caches
    purge_gpu_caches()


def _generate_sync(prompt: str, num_steps: int, guidance_scale: float, seed):
    """同步执行一次音频生成（含懒加载）。"""
    load_model()
    _touch_last_used()
    kwargs = {
        "num_steps": num_steps,
        "guidance_scale": guidance_scale,
    }
    if seed is not None:
        torch.manual_seed(int(seed))
    # 单条 prompt 返回 (1, samples) 张量；批量传 list 返回 list，逐条取首个
    audio = _model.generate(prompts=prompt, **kwargs)
    if isinstance(audio, (list, tuple)):
        audio = audio[0]
    return audio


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
        #（进程被杀即卸载，worker 内不需要 idle 循环；也不向主服务注册，
        #  否则与 supervisor 心跳撞同一 service_id，心跳字段互相覆盖）
        yield
        unload_model()
        return

    return


app = FastAPI(title="Dasheng-AudioGen 音频生成独立服务", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model_loaded": _model is not None,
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
        logger.error(f"【Dasheng服务】模型加载失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload():
    with _infer_lock:
        unload_model()
    return {"success": True, "message": "已卸载模型"}


@app.get("/model/status")
async def model_status():
    loaded = _model is not None
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    return {"model_loaded": loaded, "vram_mb": vram_mb, "gpu_id": _gpu_id}


@app.post("/generate")
async def generate(
        prompt: str = Form(..., description="结构化 prompt（须以 <|caption|> 开头，可用 model.compose_prompt 组装）"),
        num_steps: int = Form(25, description="去噪步数（默认 25）"),
        guidance_scale: float = Form(5.0, description="无分类器引导强度（默认 5.0）"),
        seed: int = Form(None, description="随机种子（复现用）"),
):
    """执行一次音频生成：结构化 prompt → 16kHz 波形。"""
    _t0 = time.time()

    if not prompt or not prompt.strip():
        raise HTTPException(status_code=400, detail="prompt 不能为空")
    if not prompt.strip().startswith("<|caption|>"):
        raise HTTPException(
            status_code=400,
            detail="prompt 必须以 <|caption|> 开头（结构化标签格式）")
    if num_steps < 1 or num_steps > 100:
        raise HTTPException(status_code=400, detail="num_steps 须在 1-100")

    logger.info(f"【Dasheng请求】prompt={prompt[:100]} | steps={num_steps} | "
                f"guidance={guidance_scale} | seed={seed}")

    try:
        loop = asyncio.get_running_loop()

        def _run():
            with _infer_lock:
                return _generate_sync(prompt.strip(), num_steps, guidance_scale, seed)

        audio = await loop.run_in_executor(None, _run)
        _t_gen_end = time.time()

        # 保存为 WAV（16kHz，模型原生输出）
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/dasheng_{timestamp}.wav"
        # generate 返回 (1, samples) 张量；torchaudio.save 需要 (channels, samples)
        wave = audio if audio.dim() == 2 else audio.unsqueeze(0)
        torchaudio.save(output_path, wave.cpu(), OUTPUT_SR)
        _t_save_end = time.time()

        duration = wave.shape[-1] / OUTPUT_SR
        logger.info(f"【Dasheng完成】输出: {output_path} | 时长: {duration:.2f}s | "
                    f"推理={(_t_gen_end - _t0):.2f}s 保存={(_t_save_end - _t_gen_end):.2f}s")
        return {
            "success": True,
            "audio_path": output_path,
            "sample_rate": OUTPUT_SR,
            "duration": round(duration, 2),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"【Dasheng服务】生成失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"detail": str(e)})


# ============================================================================
# 子进程隔离改造（fcosyvoice 模式）：
#   默认入口 = supervisor（8312，不碰 CUDA，~0 显存），懒加载时选卡 +
#              spawn worker（动态端口），空闲 900s 杀 worker——CUDA 上下文
#              随进程彻底归零，动态选卡换卡不再叠加上下文。
#   --worker 入口 = 上述全部业务逻辑，由 supervisor 经
#              CUDA_VISIBLE_DEVICES=<选中卡> 拉起。
# ============================================================================
if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        host = os.environ.get("DASHENG_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【Dasheng worker】启动 | {host}:{port} | GPU: {_gpu_id}")
        uvicorn.run(app, host=host, port=port)
    else:
        from backend.core.service_supervisor import WorkerProc, build_supervisor_app

        worker = WorkerProc(
            service_name="dasheng",
            script_path=os.path.abspath(__file__),
            needed_mb=10000,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/generate"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("DASHENG_PORT", "8312"))
        port = int(os.environ.get("DASHENG_PORT", "8312"))
        host = os.environ.get("DASHENG_HOST", "127.0.0.1")
        logger.info(f"【Dasheng supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
