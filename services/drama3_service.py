#!/usr/bin/env python3
"""Drama 3 懒加载监管服务（supervisor）。

Fish Audio Drama 3（35B MoE TTS，int4 量化 22.1GB 权重）跑在
SGLang-Omni 框架上（envs/sglang-omni/ 仓库独立 venv，Python 3.11 +
torch 2.14）。启动命令 `sgl-omni serve`，进程内含
preprocessing → tts_engine → vocoder 三个 stage 子进程，24GB 4090
上必须两卡分置：tts_engine 独占卡A（gpu_memory_fraction 0.93），
preprocessing+vocoder 共享卡B（vocoder 0.05）。

本 supervisor（主 .venv，8320 常驻）与 fcosyvoice supervisor（8319）
同构，接管 sgl-omni 的生命周期：

  1. 懒加载：POST /generate 时若 sgl-omni 不在跑，先选两张空闲卡
     （engine 卡需 ≥21000MB，辅助卡需 ≥9000MB），拉起后轮询
     /health 直到 healthy（冷启动 ~3-8 分钟），再转发请求
  2. 空闲卸载：last_used 超过 IDLE_TIMEOUT(默认 900s) 杀进程树，
     释放两张整卡
  3. OOM 驱逐兼容：POST /model/unload 真实卸载（杀进程树）
  4. 注册表心跳：60s 上报 model_loaded / vram_used_mb / 两卡 gpu_id

API 契约（与 sgl-omni 原生一致，JSON in → WAV bytes out）：
  POST /v1/audio/speech {"input", "references": [{"audio_path", "text"}],
                         "stream": false, "response_format": "wav"}

选卡不 import torch：supervisor 自身不占 GPU，只经 CUDA_VISIBLE_DEVICES
控制子进程的可见卡。环境变量注入的 stage gpu 是 sgl-omni 的本地索引，
与可见卡的相对顺序一一对应。
"""

import asyncio
import os
import sys
import signal
import subprocess
import time
from contextlib import asynccontextmanager

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Response

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

SERVICE_ID = "drama3"
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))
LOAD_TIMEOUT = int(os.environ.get("DRAMA3_LOAD_TIMEOUT", "600"))
ENGINE_NEEDED_MB = int(os.environ.get("DRAMA3_ENGINE_MB", "21000"))
AUX_NEEDED_MB = int(os.environ.get("DRAMA3_AUX_MB", "9000"))

# sgl-omni 本体地址（拉起后监听）
DRAMA3_HOST = os.environ.get("DRAMA3_HOST", "127.0.0.1")
DRAMA3_PORT = int(os.environ.get("DRAMA3_BODY_PORT", "8321"))
DRAMA3_URL = f"http://{DRAMA3_HOST}:{DRAMA3_PORT}"

# sglang-omni 仓库与权重
SGL_OMNI_DIR = os.environ.get("SGL_OMNI_DIR", os.path.join(PROJECT_ROOT, "envs", "sglang-omni"))
DRAMA3_MODEL_PATH = os.environ.get(
    "DRAMA3_MODEL_PATH",
    os.path.join(
        PROJECT_ROOT,
        "models", "hf_cache", "hub",
        "models--fishaudio--drama-3-int4", "snapshots",
        "a6f588691a13b6607cb09f9800556487ab7aa0fe",
    ),
)
DRAMA3_STDOUT = os.environ.get("DRAMA3_STDOUT", "")

# supervisor 自身地址
SIDECAR_PORT = int(os.environ.get("DRAMA3_SIDECAR_PORT", "8320"))

_main_service_url = None
_heartbeat_task = None

# ---- sgl-omni 进程状态 ----
_omni_proc = None           # Popen 对象（supervisor 拉起的）
_gpu_ids = None             # (engine_gpu, aux_gpu) 物理卡号
_last_used = None           # 最后一次成功生成的时间戳
_load_lock = asyncio.Lock()


# ========== 进程树归集与显存查询 ==========

def _collect_tree_pids(root_pid: int) -> list:
    """从 root_pid 向下遍历子进程树（sgl-omni spawn 的 stage 是子进程）。"""
    pids = [root_pid]
    try:
        import psutil
        proc = psutil.Process(root_pid)
        for child in proc.children(recursive=True):
            pids.append(child.pid)
    except Exception:
        pass
    return pids


def _query_vram_mb() -> int:
    """nvidia-smi 按进程查显存，归集 sgl-omni 进程树的占用（MB）。"""
    pids = _live_omni_pids()
    if not pids:
        return 0
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        total = 0
        for line in out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) != 2:
                continue
            try:
                if int(parts[0]) in pids:
                    total += int(parts[1])
            except ValueError:
                continue
        return total
    except Exception:
        return 0


def _live_omni_pids() -> list:
    """归集当前存活的 sgl-omni 进程树 PID。"""
    global _omni_proc
    if _omni_proc is not None and _omni_proc.poll() is None:
        return _collect_tree_pids(_omni_proc.pid)
    # 兜底：supervisor 重启后 sgl-omni 可能还是外部拉起的旧进程
    try:
        out = subprocess.run(["pgrep", "-f", "sglang_omni"],
                             capture_output=True, text=True, timeout=5)
        roots = [int(x) for x in out.stdout.split()]
        pids = list(roots)
        for r in roots:
            pids.extend(_collect_tree_pids(r))
        return pids
    except Exception:
        return []


# ========== sgl-omni 本体生命周期 ==========

def _omni_ready() -> bool:
    """/health 返回 200 且 status=healthy（模型加载完成、warmup 过）。"""
    try:
        resp = requests.get(f"{DRAMA3_URL}/health", timeout=3)
        return resp.status_code == 200
    except Exception:
        return False


_last_gpu_snapshot = None  # 最近一次选卡的空闲显存快照 {gpu_id: free_mb}

def _pick_gpus():
    """选两张空闲卡：engine 卡（≥ENGINE_NEEDED_MB）+ 辅助卡
    （≥AUX_NEEDED_MB，承载 preprocessing 6GiB reserve + vocoder 5%）。

    与 gpu_picker 原语同款策略（预测余量排序），但不 import torch。
    返回 (engine_gpu, aux_gpu)；失败返回 None 并把快照留在
    _last_gpu_snapshot 供 503 报错附详情。
    """
    global _last_gpu_snapshot
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "gpu_picker", os.path.join(PROJECT_ROOT, "backend", "core", "gpu_picker.py"))
    picker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(picker)
    candidates = picker.parse_candidates()
    free, neighbors = picker.query_free_mb()
    _last_gpu_snapshot = dict(free)
    engine = picker.pick_free_gpu("drama3-engine", ENGINE_NEEDED_MB, candidates)
    if engine is None:
        return None
    # 辅助卡可与 engine 同候选集，但不能是同一张
    aux = picker.pick_free_gpu("drama3-aux", AUX_NEEDED_MB, candidates,
                               exclude={engine})
    if aux is None:
        return None
    print(f"[drama3-supervisor] 选卡: engine GPU {engine} (空闲 {free.get(engine, '?')}MB, "
          f"需 {ENGINE_NEEDED_MB}MB) + aux GPU {aux} (空闲 {free.get(aux, '?')}MB, "
          f"需 {AUX_NEEDED_MB}MB) | 邻居 {neighbors.get(engine, 0)}/{neighbors.get(aux, 0)}个",
          flush=True)
    return engine, aux


def _spawn_omni(engine_gpu: int, aux_gpu: int):
    """拉起 sgl-omni serve（独立 venv，两卡分置 stage）。

    CUDA_VISIBLE_DEVICES 只暴露这两张卡，stage 的 --<stage>.gpu 是
    本地索引：engine 卡排前面（索引0），辅助卡索引1。
    """
    global _omni_proc, _gpu_ids
    env = dict(os.environ)
    visible = f"{engine_gpu},{aux_gpu}"
    env["CUDA_VISIBLE_DEVICES"] = visible
    env["HF_HUB_OFFLINE"] = "1"
    # 缓存重定向：与主服务约定一致（root 拥有 ~/.triton 等，tplink 无写权限）
    cache_base = os.path.join(PROJECT_ROOT, "models", "torch_cache")
    env.setdefault("TRITON_CACHE_DIR", os.path.join(cache_base, "triton"))
    env.setdefault("TORCHINDUCTOR_CACHE_DIR", os.path.join(cache_base, "inductor"))
    env.setdefault("SGLANG_TORCH_COMPILE_CACHE", os.path.join(cache_base, "sglang"))

    cmd = [
        os.path.join(SGL_OMNI_DIR, ".venv", "bin", "sgl-omni"), "serve",
        "--model-path", DRAMA3_MODEL_PATH,
        "--host", DRAMA3_HOST,
        "--port", str(DRAMA3_PORT),
        # 两卡分置：engine 独占本地卡0（int4 权重 20.8GB + KV，4090 24GB 拉到 0.93）
        # preprocessing(6GiB reserve) + vocoder 共置本地卡1
        "--tts_engine.gpu", "0",
        "--tts_engine.gpu_memory_fraction", "0.93",
        "--preprocessing.gpu", "1",
        "--vocoder.gpu", "1",
        "--vocoder.gpu_memory_fraction", "0.05",
        "--allowed-local-media-path", PROJECT_ROOT,
    ]
    log_fp = open(DRAMA3_STDOUT, "a", buffering=1) if DRAMA3_STDOUT else subprocess.DEVNULL
    _omni_proc = subprocess.Popen(cmd, cwd=SGL_OMNI_DIR, env=env, stdout=log_fp,
                                  stderr=subprocess.STDOUT, start_new_session=True)
    _gpu_ids = (str(engine_gpu), str(aux_gpu))
    print(f"[drama3-supervisor] 已拉起 sgl-omni (PID: {_omni_proc.pid}, "
          f"engine GPU: {engine_gpu}, aux GPU: {aux_gpu}, 端口: {DRAMA3_PORT})", flush=True)


def _kill_omni(reason: str):
    """杀掉 sgl-omni 进程树（空闲卸载/OOM 驱逐/停服），释放两张整卡。"""
    global _omni_proc, _gpu_ids, _last_used
    if _omni_proc is None or _omni_proc.poll() is not None:
        _omni_proc = None
        return
    pid = _omni_proc.pid
    print(f"[drama3-supervisor] 正在卸载 Drama 3（{reason}）| PID: {pid}", flush=True)
    try:
        # start_new_session=True 使进程自成一个进程组，组杀干净（含 stage 子进程）
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            _omni_proc.terminate()
        except Exception:
            pass
    try:
        _omni_proc.wait(timeout=30)
    except Exception:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            pass
        try:
            _omni_proc.wait(timeout=10)
        except Exception:
            pass
    _omni_proc = None
    _gpu_ids = None
    _last_used = None
    # 端口释放兜底等待
    for _ in range(20):
        if not _live_omni_pids():
            break
        time.sleep(1)
    print(f"[drama3-supervisor] Drama 3 已卸载，两张卡显存已释放（{reason}）", flush=True)


async def ensure_loaded() -> tuple:
    """确保 sgl-omni 已就绪。不在跑则拉起（含选卡），返回两卡 gpu_id。

    返回值：(engine_gpu, aux_gpu)；失败抛 HTTPException。
    """
    global _last_used
    async with _load_lock:
        if _omni_proc is not None and _omni_proc.poll() is None and _omni_ready():
            _last_used = time.time()
            return _gpu_ids
        # 进程在但未就绪（加载中）或不在（冷启动）
        if _omni_proc is not None and _omni_proc.poll() is None and not _omni_ready():
            # 已有加载中的进程，等它
            pass
        else:
            # 冷启动：选卡 + 拉起
            if not SGL_OMNI_DIR or not os.path.isdir(SGL_OMNI_DIR):
                raise HTTPException(500, f"SGL_OMNI_DIR 未配置或不存在: {SGL_OMNI_DIR}")
            if not os.path.isfile(os.path.join(DRAMA3_MODEL_PATH, "config.json")):
                raise HTTPException(
                    500, f"Drama 3 权重不完整: {DRAMA3_MODEL_PATH}（缺 config.json）")
            gpus = _pick_gpus()
            if gpus is None:
                free_desc = ""
                if _last_gpu_snapshot:
                    free_desc = "，当前各卡空闲: " + ", ".join(
                        f"GPU{g} {m//1024}GB" for g, m in sorted(_last_gpu_snapshot.items()))
                raise HTTPException(
                    503, f"显存不足：需要一张 ≥{ENGINE_NEEDED_MB//1024}GB（engine）和一张 "
                         f"≥{AUX_NEEDED_MB//1024}GB（辅助）的空闲卡{free_desc}。"
                         f"请联系管理员释放 GPU 显存，或稍后重试")
            _spawn_omni(*gpus)
        # 轮询 /health（含加载中复用路径）
        t0 = time.time()
        while time.time() - t0 < LOAD_TIMEOUT:
            if _omni_proc is None or _omni_proc.poll() is not None:
                raise HTTPException(500, "sgl-omni 进程意外退出，详见 drama3.log.stdout")
            if _omni_ready():
                _last_used = time.time()
                print(f"[drama3-supervisor] Drama 3 就绪 | 冷启动耗时 {time.time()-t0:.0f}s", flush=True)
                return _gpu_ids
            await asyncio.sleep(5)
        raise HTTPException(504, f"Drama 3 加载超时（{LOAD_TIMEOUT}s），详见 drama3.log.stdout")


# ========== 主服务注册表心跳 ==========

def _heartbeat():
    try:
        loaded = _omni_proc is not None and _omni_proc.poll() is None and _omni_ready()
        vram_mb = _query_vram_mb() if loaded else 0
        gpu_id = _gpu_ids[0] if loaded and _gpu_ids else None
        requests.post(
            f"{_main_service_url}/services/heartbeat",
            json={
                "service_id": SERVICE_ID,
                "model_loaded": loaded,
                "vram_used_mb": vram_mb,
                "last_used_time": _last_used,
                # 未加载时为 None：空闲服务不占任何卡；加载中上报 engine 卡，
                # OOM 驱逐按 gpu_id 分组时驱逐请求会打到 supervisor 的 /model/unload
                "gpu_id": gpu_id,
                "host": DRAMA3_HOST,
                "port": SIDECAR_PORT,
            },
            timeout=5, verify=False,
        )
    except Exception as e:
        print(f"[drama3-supervisor] 心跳上报失败（下一轮重试）: {e}", flush=True)


async def _background_loop():
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        # 心跳
        await asyncio.to_thread(_heartbeat)
        # 空闲卸载
        global _last_used
        if (_omni_proc is not None and _omni_proc.poll() is None
                and _last_used is not None
                and time.time() - _last_used > IDLE_TIMEOUT):
            # 与加载互斥：trylock 拿不到说明正在加载/生成，跳过本轮
            if _load_lock.locked():
                print("[drama3-supervisor] 空闲卸载跳过：加载/生成进行中", flush=True)
            else:
                await asyncio.to_thread(_kill_omni, f"空闲超过 {IDLE_TIMEOUT}s")


# ========== FastAPI 端点 ==========

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _heartbeat_task, _main_service_url, _omni_proc, _gpu_ids
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    # supervisor 重启后收编外部拉起的旧 sgl-omni 进程（避免双拉起）
    try:
        out = subprocess.run(["pgrep", "-f", "sglang_omni"],
                             capture_output=True, text=True, timeout=5)
        old_pids = [int(x) for x in out.stdout.split()]
    except Exception:
        old_pids = []
    if old_pids:
        print(f"[drama3-supervisor] 收编旧 sgl-omni 进程（杀掉后懒加载重建）: {old_pids}", flush=True)
        for p in old_pids:
            try:
                os.kill(p, signal.SIGTERM)
            except Exception:
                pass
        await asyncio.sleep(3)
        for p in old_pids:
            try:
                os.kill(p, signal.SIGKILL)
            except Exception:
                pass
        _omni_proc = None
        _gpu_ids = None

    # 注册（心跳自带自动注册，这里只是让注册尽早发生）
    for attempt in range(3):
        try:
            requests.post(
                f"{_main_service_url}/services/register",
                json={"service_id": SERVICE_ID, "port": SIDECAR_PORT,
                      "host": DRAMA3_HOST, "gpu_id": None},  # supervisor 不占卡
                timeout=5, verify=False,
            )
            print(f"[drama3-supervisor] 已注册到主服务 (supervisor: {SIDECAR_PORT})", flush=True)
            break
        except Exception as e:
            print(f"[drama3-supervisor] 注册失败（重试 {attempt + 1}/3）: {e}", flush=True)
            await asyncio.sleep(2)

    _heartbeat_task = asyncio.create_task(_background_loop())
    yield

    if _heartbeat_task:
        _heartbeat_task.cancel()
    if _omni_proc is not None and _omni_proc.poll() is None:
        await asyncio.to_thread(_kill_omni, "supervisor 停止")
    try:
        requests.post(
            f"{_main_service_url}/services/unregister",
            json={"service_id": SERVICE_ID},
            timeout=5, verify=False,
        )
        print("[drama3-supervisor] 已从主服务注销", flush=True)
    except Exception:
        pass


app = FastAPI(title="Drama 3 懒加载监管服务", lifespan=lifespan)


@app.get("/health")
async def health():
    """supervisor 存活探测。sgl-omni 本体状态看 /status。"""
    return {"status": "ok", "omni_running": _omni_proc is not None and _omni_proc.poll() is None,
            "omni_ready": _omni_ready()}


@app.get("/status")
async def status():
    return {
        "omni_running": _omni_proc is not None and _omni_proc.poll() is None,
        "omni_ready": _omni_ready(),
        "gpu_ids": list(_gpu_ids) if _gpu_ids else None,
        "last_used": _last_used,
        "idle_seconds": int(time.time() - _last_used) if _last_used else None,
        "vram_used_mb": _query_vram_mb(),
    }


@app.post("/generate")
async def generate(request: dict):
    """透明转发到 sgl-omni /v1/audio/speech，必要时先冷启动加载。

    请求/响应体与 sgl-omni 原生 OpenAI 接口一致
    （JSON in → WAV bytes out）。
    """
    await ensure_loaded()
    try:
        resp = await asyncio.to_thread(
            requests.post, f"{DRAMA3_URL}/v1/audio/speech", json=request, timeout=1200)
    except requests.Timeout:
        raise HTTPException(504, "Drama 3 生成超时（1200s）")
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, f"Drama 3 服务错误: {resp.text[:300]}")
    return Response(content=resp.content, media_type=resp.headers.get("content-type", "audio/wav"))


@app.post("/model/unload")
async def model_unload():
    """OOM 驱逐链路：真实卸载（杀 sgl-omni 进程树，释放两张卡）。"""
    global _omni_proc
    if _omni_proc is None or _omni_proc.poll() is not None:
        return {"success": True, "detail": "Drama 3 本就未加载"}
    async with _load_lock:
        if _omni_proc is not None and _omni_proc.poll() is None:
            await asyncio.to_thread(_kill_omni, "OOM 驱逐")
    # 立即补发心跳：不等 60s 周期，注册表/设备页马上翻成"未加载"
    await asyncio.to_thread(_heartbeat)
    return {"success": True, "detail": "Drama 3 已卸载"}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=SIDECAR_PORT, log_level="info")
