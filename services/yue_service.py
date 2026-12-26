#!/usr/bin/env python3
"""YuE2 歌曲生成独立微服务（端口 8311）。

YuE2（m-a-p，2026-09）：歌词 + 风格 → 可编辑 ABC 乐谱 → 完整歌曲（人声+伴奏，
48kHz 立体声）。AR-NAR Mixture-of-Transformers 主干先自回归预测乐谱与语义
token，再用流匹配生成声学 latent，VAE 解码为音频。

与其它子服务的差异：依赖 Python 3.12 + torch 2.10，运行在独立 venv
（envs/YuE/.venv，与主服务 .venv 隔离），因此本文件不 import backend 包，
日志器改为本文件内实现（接口与 backend.logger_config.setup_service_logger
对齐）。模型文件本地离线加载：
  models/YuE2/YuE2-3B   主模型（6.8GB safetensors + qwen.tiktoken）
  models/YuE2/YuE2-Vae  VAE 解码器（0.5GB）

显存：bf16 常驻 ~7GB，推理峰值 ~8GB（实测 4090）。auto 时由
start_server.sh 从主进程 4 卡之外独立选卡（≥10000MB 空闲），不与本地引擎共享。

懒加载 + 推理线程锁 + 心跳注册 + 空闲卸载，与 vevo_service.py 同构。
"""

import os
import sys
import gc
import time
import threading
import asyncio
import logging
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

os.chdir(PROJECT_ROOT)
# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv

# ---------- 日志（本服务不依赖 backend 包，独立实现同构日志器） ----------
LOG_DIR = os.path.join(PROJECT_ROOT, "logs", "services")
os.makedirs(LOG_DIR, exist_ok=True)

logger = logging.getLogger("yue_service")
logger.setLevel(logging.INFO)
logger.propagate = False
if not logger.handlers:
    _handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "yue.log"),
        maxBytes=50 * 1024 * 1024, backupCount=5, encoding="utf-8",
    )
    _handler.setFormatter(logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    logger.addHandler(_handler)

import torch  # noqa: E402
from fastapi import FastAPI, Form, HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from yue2 import YuE2Pipeline  # noqa: E402  （YuE venv 内安装的 yue2-infer）

# ---------- 模型路径（绝对路径；pipeline 对相对路径会直接报 FileNotFoundError） ----------
YUE2_MODEL_DIR = os.path.join(PROJECT_ROOT, "models", "YuE2", "YuE2-3B")
YUE2_VAE_DIR = os.path.join(PROJECT_ROOT, "models", "YuE2", "YuE2-Vae")

OUTPUT_SR = 48000   # YuE2 固定 48kHz 立体声
VALID_COT = ("full", "melody", "off")

# 全局 pipeline 容器（懒加载）
_pipe = None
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
        ("主模型 config", os.path.join(YUE2_MODEL_DIR, "config.json")),
        ("主模型权重", os.path.join(YUE2_MODEL_DIR, "model.safetensors")),
        ("tiktoken 词表", os.path.join(YUE2_MODEL_DIR, "qwen.tiktoken")),
        ("VAE config", os.path.join(YUE2_VAE_DIR, "config.json")),
        ("VAE 权重", os.path.join(YUE2_VAE_DIR, "model.safetensors")),
    ]
    missing = [(n, p) for n, p in required if not os.path.isfile(p)]
    if missing:
        for n, p in missing:
            logger.error(f"【YuE服务】缺失模型文件: {n} -> {p}")
        raise FileNotFoundError(f"YuE2 模型文件缺失: {[n for n, _ in missing]}")
    logger.info("【YuE服务】模型文件检查通过")


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


def load_model():
    """构建 YuE2Pipeline（含权重哈希校验，~10s）。模型权重懒加载在首次生成时进行。

    加载前动态选卡：本服务独立 venv 不 import backend 包，gpu_picker
    （backend/core/gpu_picker.py，模块自身无 backend 依赖）按文件路径加载。
    """
    global _pipe, _gpu_id
    if _pipe is not None:
        _touch_last_used()
        return

    # 动态选卡（懒加载时各卡空闲情况可能已变化；YuE bf16 常驻 ~7GB 峰值 ~8GB）
    import importlib.util
    _picker_spec = importlib.util.spec_from_file_location(
        "gpu_picker", os.path.join(PROJECT_ROOT, "backend", "core", "gpu_picker.py"))
    _picker = importlib.util.module_from_spec(_picker_spec)
    _picker_spec.loader.exec_module(_picker)
    if IS_WORKER:
        # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
        # 进程内唯一可见卡即选中卡，不再自行选卡
        _gpu_id = os.environ.get("GPU_ID", "0")
    else:
        new_gpu = _picker.ensure_gpu_for_load("yue", 10000)
        if new_gpu is None:
            raise RuntimeError("所有候选 GPU 显存不足（≥10000MB），无法加载模型")
        _gpu_id = str(new_gpu)

    device = "cuda" if torch.cuda.is_available() else "cpu"
    logger.info("【YuE服务】正在初始化 pipeline...")
    _t0 = time.time()
    _pipe = YuE2Pipeline.from_pretrained(
        YUE2_MODEL_DIR, vae=YUE2_VAE_DIR, device=device, progress=False)
    _touch_last_used()
    logger.info(f"【YuE服务】pipeline 就绪（模型懒加载）| GPU: {_gpu_id} | 耗时 {time.time() - _t0:.2f}s")


def unload_model():
    """卸载模型释放显存（空闲超时/主动卸载时调用）。"""
    global _pipe
    # 早退陷阱修复：模型为 None 也执行缓存清扫（僵尸缓存自愈）
    from backend.core.gpu_picker import purge_gpu_caches
    if _pipe is None:
        purge_gpu_caches()
        return
    logger.info("【YuE服务】卸载模型，释放显存")
    try:
        _pipe.close()
    except Exception as e:
        logger.warning(f"【YuE服务】close 异常（忽略）: {e}")
    _pipe = None
    from backend.core.gpu_picker import purge_gpu_caches
    purge_gpu_caches()


def _generate_sync(style: str, lyrics: str, cot: str, seed, abc):
    """同步执行一次歌曲生成（含懒加载）。"""
    load_model()
    _touch_last_used()
    kwargs = {}
    if seed is not None:
        kwargs["seed"] = int(seed)
    if abc:
        kwargs["abc"] = abc
    song = _pipe(style=style, lyrics=lyrics, cot=cot, **kwargs)
    return song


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


app = FastAPI(title="YuE2 歌曲生成独立服务", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model_loaded": _pipe is not None,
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
        logger.error(f"【YuE服务】模型加载失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload():
    with _infer_lock:
        unload_model()
    return {"success": True, "message": "已卸载模型"}


@app.get("/model/status")
async def model_status():
    loaded = _pipe is not None
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    return {"model_loaded": loaded, "vram_mb": vram_mb, "gpu_id": _gpu_id}


@app.post("/generate")
async def generate(
        style: str = Form(..., description="风格描述（语言/曲风/人声/乐器/BPM）"),
        lyrics: str = Form(..., description="歌词（支持 [Verse]/[Chorus] 段落标记）"),
        cot: str = Form("full", description="乐谱规划模式 full/melody/off"),
        seed: int = Form(None, description="随机种子（复现用）"),
        abc: str = Form(None, description="外部 ABC 乐谱（需 cot=full/melody）"),
):
    """执行一次歌曲生成：style + lyrics → 48kHz 立体声完整歌曲。"""
    _t0 = time.time()

    if not style or not style.strip():
        raise HTTPException(status_code=400, detail="style 不能为空")
    if not lyrics or not lyrics.strip():
        raise HTTPException(status_code=400, detail="lyrics 不能为空")
    if cot not in VALID_COT:
        raise HTTPException(status_code=400, detail=f"cot 必须是 {'/'.join(VALID_COT)}")
    if abc and cot == "off":
        raise HTTPException(status_code=400, detail="外部乐谱要求 cot=full 或 melody")

    logger.info(f"【YuE请求】style={style[:80]} | lyrics={len(lyrics)}字 | "
                f"cot={cot} | seed={seed} | abc={'有' if abc else '无'}")

    try:
        loop = asyncio.get_running_loop()

        def _run():
            with _infer_lock:
                return _generate_sync(style.strip(), lyrics.strip(), cot, seed, abc)

        song = await loop.run_in_executor(None, _run)
        _t_gen_end = time.time()

        # 保存为 24bit FLAC（YuE2 原生输出格式）
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/yue_{timestamp}.flac"
        song.save(output_path)
        _t_save_end = time.time()

        duration = len(song.audio) / song.sample_rate
        truncated = song.truncated
        logger.info(f"【YuE完成】输出: {output_path} | 时长: {duration:.2f}s | "
                    f"推理={(_t_gen_end - _t0):.2f}s 保存={(_t_save_end - _t_gen_end):.2f}s | "
                    f"截断: {truncated}")
        return {
            "success": True,
            "audio_path": output_path,
            "sample_rate": song.sample_rate,
            "duration": round(duration, 2),
            "truncated": truncated,
            "abc": song.abc,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"【YuE服务】生成失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"detail": str(e)})


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        #（本服务跑在独立 venv，supervisor 用 YUE_VENV 解释器拉起）
        host = os.environ.get("YUE_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【YuE worker】启动 | {host}:{port}")
        uvicorn.run(app, host=host, port=port)
    else:
        # ============================================================================
        # 子进程隔离改造（fcosyvoice 模式）：
        #   默认入口 = supervisor（8311 不变，不碰 CUDA，~0 显存），
        #              懒加载时选卡 + spawn worker（动态端口），
        #              空闲超时杀 worker——CUDA 上下文随进程彻底归零。
        # ============================================================================
        import importlib.util
        _sup_spec = importlib.util.spec_from_file_location(
            "service_supervisor",
            os.path.join(PROJECT_ROOT, "backend", "core", "service_supervisor.py"))
        _sup = importlib.util.module_from_spec(_sup_spec)
        _sup_spec.loader.exec_module(_sup)

        _yue_venv = os.environ.get("YUE_VENV", os.path.join(PROJECT_ROOT, "envs", "YuE", ".venv"))
        worker = _sup.WorkerProc(
            service_name="yue",
            script_path=os.path.abspath(__file__),
            needed_mb=10000,
            logger=logger,
            python_bin=os.path.join(_yue_venv, "bin", "python"),
        )
        supervisor_app = _sup.build_supervisor_app(
            worker,
            proxy_paths=["/generate"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("YUE_PORT", "8311"))
        host = os.environ.get("YUE_HOST", "127.0.0.1")
        port = int(os.environ.get("YUE_PORT", "8311"))
        logger.info(f"【YuE supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
