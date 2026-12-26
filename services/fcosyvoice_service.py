#!/usr/bin/env python3
"""Faster CosyVoice 懒加载监管服务（supervisor）。

fcv 本体（yuekai/faster-cosyvoice）是外部仓库自带的
faster-cosyvoice-server（独立 uv venv，启动即全量加载 ~150s，
vLLM 常驻 ~16.5GB 显存）。之前由 start_server.sh 直接拉起常驻，
7 号卡 24GB 被一个引擎独占，不划算。

本 supervisor（主 .venv，8319 常驻）接管 fcv 本体的生命周期：

  1. 懒加载：POST /generate 时若 fcv 不在跑，先拉起（拉起前
     gpu_picker 动态选卡——GPU7 若被外部进程占满会自动换卡），
     轮询 /ready 最多 240s，就绪后转发请求
  2. 空闲卸载：last_used 超过 IDLE_TIMEOUT(默认 900s) 时杀掉
     fcv 进程树，释放整卡
  3. OOM 驱逐兼容：POST /model/unload 真实卸载（杀进程树），
     同卡其他服务 OOM 时可驱逐 fcv 腾显存
  4. 注册表心跳：60s 上报 model_loaded / vram_used_mb（nvidia-smi
     按进程树归集——vLLM EngineCore 子进程 cmdline 是
     "VLLM::EngineCore"，pgrep -f 匹配不到，须 psutil 遍历子进程树）

选卡不 import torch：supervisor 自身不占 GPU，只通过
CUDA_VISIBLE_DEVICES 控制子进程的可见卡。
"""

import asyncio
import os
import shutil
import signal
import subprocess
import time
from contextlib import asynccontextmanager

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import JSONResponse

SERVICE_ID = "fcosyvoice"
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))
LOAD_TIMEOUT = int(os.environ.get("FCV_LOAD_TIMEOUT", "240"))
NEEDED_MB = int(os.environ.get("FCV_NEEDED_MB", "18000"))

# fcv 本体地址（拉起后监听）
FCV_HOST = os.environ.get("FCOSYVOICE_HOST", "127.0.0.1")
FCV_PORT = int(os.environ.get("FCOSYVOICE_PORT", "8318"))
FCV_URL = f"http://{FCV_HOST}:{FCV_PORT}"

# fcv 仓库与启动命令
FCV_DIR = os.environ.get(
    "FCV_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "envs", "faster-cosyvoice"))
FCV_STDOUT = os.environ.get("FCV_STDOUT", "")

# supervisor 自身地址
SIDECAR_PORT = int(os.environ.get("FCV_SIDECAR_PORT", "8319"))

_main_service_url = None
_heartbeat_task = None
_idle_task = None

# ---- fcv 进程状态 ----
_fcv_proc = None          # Popen 对象（supervisor 拉起的）
_fcv_gpu_id = None        # 当前占用的物理卡号
_last_used = None         # 最后一次成功生成的时间戳
_load_lock = asyncio.Lock()


# ========== 进程树归集与显存查询 ==========

def _collect_tree_pids(root_pid: int) -> list:
    """从 root_pid 向下遍历子进程树（EngineCore 是子进程，cmdline 伪装）。"""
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
    """nvidia-smi 按进程查显存，归集 fcv 进程树的占用（MB）。"""
    pids = _live_fcv_pids()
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


def _live_fcv_pids() -> list:
    """归集当前存活的 fcv 进程树 PID。"""
    global _fcv_proc
    if _fcv_proc is not None and _fcv_proc.poll() is None:
        return _collect_tree_pids(_fcv_proc.pid)
    # 兜底：supervisor 重启后 fcv 可能还是外部拉起的旧进程
    try:
        out = subprocess.run(["pgrep", "-f", "faster_cosyvoice.server.cli"],
                             capture_output=True, text=True, timeout=5)
        roots = [int(x) for x in out.stdout.split()]
        pids = list(roots)
        for r in roots:
            pids.extend(_collect_tree_pids(r))
        return pids
    except Exception:
        return []


# ========== fcv 本体生命周期 ==========

def _fcv_ready() -> bool:
    """/ready 反映模型加载完成（/health 仅进程存活）。"""
    try:
        return requests.get(f"{FCV_URL}/ready", timeout=3).status_code == 200
    except Exception:
        return False


_last_gpu_snapshot = None  # 最近一次选卡的空闲显存快照 {gpu_id: free_mb}

def _pick_gpu() -> int:
    """加载前动态选卡（不 import torch，仅查空闲显存）。

    用 gpu_picker 的 query/pick 原语（模块无 backend 依赖，按文件路径加载）；
    候选列表由 start_server.sh 通过 GPU_CANDIDATES 注入（如 "7" 或全卡）。
    选卡失败时把空闲快照留在 _last_gpu_snapshot，供 503 报错附上各卡详情。
    """
    global _last_gpu_snapshot
    import importlib.util
    # fcosyvoice_service.py 在 services/ 下，项目根需上溯一层
    root = os.environ.get("PROJECT_ROOT", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    spec = importlib.util.spec_from_file_location(
        "gpu_picker", os.path.join(root, "backend", "core", "gpu_picker.py"))
    picker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(picker)
    candidates = picker.parse_candidates()
    free, neighbors = picker.query_free_mb()
    _last_gpu_snapshot = dict(free)
    gpu = picker.pick_free_gpu("fcosyvoice", NEEDED_MB, candidates)
    if gpu is None:
        return None
    print(f"[fcv-supervisor] 选卡: 候选 {candidates} → GPU {gpu} "
          f"(空闲 {free.get(gpu, '?')}MB, 邻居 {neighbors.get(gpu, 0)}个, 需 {NEEDED_MB}MB)", flush=True)
    return gpu


def _spawn_fcv(gpu_id: int):
    """拉起 fcv 本体进程（独立 venv，环境变量缓存重定向）。"""
    global _fcv_proc, _fcv_gpu_id
    env = dict(os.environ)
    env["CUDA_VISIBLE_DEVICES"] = str(gpu_id)
    env["FLASHINFER_WORKSPACE_BASE"] = os.path.join(FCV_DIR, ".flashinfer-ws")
    env["VLLM_CACHE_ROOT"] = os.path.join(FCV_DIR, ".vllm-cache")
    env["TRITON_CACHE_DIR"] = os.path.join(FCV_DIR, ".triton-cache")
    env["VLLM_CONFIG_ROOT"] = os.path.join(FCV_DIR, ".config-vllm")
    env["HF_HUB_OFFLINE"] = "1"
    cmd = [
        os.path.join(FCV_DIR, ".venv", "bin", "python"), "-m", "faster_cosyvoice.server.cli",
        "--host", FCV_HOST, "--port", str(FCV_PORT),
        "--target-model", os.path.join(FCV_DIR, "models/Fun-CosyVoice3-0.5B-2512-LLM-HF"),
        "--draft-model", os.path.join(FCV_DIR, "models/cosyvoice3_llm_dspark"),
        "--token2wav-dir", os.path.join(FCV_DIR, "models/Fun-CosyVoice3-0.5B-2512"),
        "--token2wav-device", "cuda:0",
        "--gpu-memory-utilization", "0.45",
    ]
    log_fp = open(FCV_STDOUT, "a", buffering=1) if FCV_STDOUT else subprocess.DEVNULL
    _fcv_proc = subprocess.Popen(cmd, cwd=FCV_DIR, env=env, stdout=log_fp,
                                 stderr=subprocess.STDOUT, start_new_session=True)
    _fcv_gpu_id = str(gpu_id)
    print(f"[fcv-supervisor] 已拉起 fcv 本体 (PID: {_fcv_proc.pid}, GPU: {gpu_id}, 端口: {FCV_PORT})", flush=True)


def _kill_fcv(reason: str):
    """杀掉 fcv 进程树（空闲卸载/OOM 驱逐/停服）。"""
    global _fcv_proc, _fcv_gpu_id, _last_used
    if _fcv_proc is None or _fcv_proc.poll() is not None:
        _fcv_proc = None
        return
    pid = _fcv_proc.pid
    print(f"[fcv-supervisor] 正在卸载 fcv（{reason}）| PID: {pid}", flush=True)
    try:
        # start_new_session=True 使进程自成一个进程组，组杀干净（含 EngineCore）
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            _fcv_proc.terminate()
        except Exception:
            pass
    try:
        _fcv_proc.wait(timeout=20)
    except Exception:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            pass
        try:
            _fcv_proc.wait(timeout=5)
        except Exception:
            pass
    _fcv_proc = None
    _fcv_gpu_id = None
    _last_used = None
    # 端口释放兜底等待
    for _ in range(10):
        if not _live_fcv_pids():
            break
        time.sleep(1)
    print(f"[fcv-supervisor] fcv 已卸载，显存已释放（{reason}）", flush=True)


async def ensure_loaded() -> str:
    """确保 fcv 已就绪。不在跑则拉起（含选卡），返回当前 GPU 号。

    返回值：gpu_id 字符串；失败抛 HTTPException。
    """
    global _last_used
    async with _load_lock:
        if _fcv_proc is not None and _fcv_proc.poll() is None and _fcv_ready():
            _last_used = time.time()
            return _fcv_gpu_id
        # 进程在但未就绪（加载中）或不在（冷启动）
        if _fcv_proc is not None and _fcv_proc.poll() is None and not _fcv_ready():
            # 已有加载中的进程，等它
            pass
        else:
            # 冷启动：选卡 + 拉起
            if not FCV_DIR or not os.path.isdir(FCV_DIR):
                raise HTTPException(500, f"FCV_DIR 未配置或不存在: {FCV_DIR}")
            gpu = _pick_gpu()
            if gpu is None:
                free_desc = ""
                if _last_gpu_snapshot:
                    free_desc = "，当前各卡空闲: " + ", ".join(
                        f"GPU{g} {m//1024}GB" for g, m in sorted(_last_gpu_snapshot.items()))
                raise HTTPException(
                    503, f"显存不足：没有 GPU 满足 {NEEDED_MB//1024}GB 空闲{free_desc}。"
                         f"请联系管理员释放 GPU 显存，或稍后重试")
            _spawn_fcv(gpu)
        # 轮询 /ready（含加载中复用路径）
        t0 = time.time()
        while time.time() - t0 < LOAD_TIMEOUT:
            if _fcv_proc is None or _fcv_proc.poll() is not None:
                raise HTTPException(500, "fcv 本体进程意外退出，详见 fcv.log.stdout")
            if _fcv_ready():
                _last_used = time.time()
                print(f"[fcv-supervisor] fcv 就绪 | 冷启动耗时 {time.time()-t0:.0f}s", flush=True)
                return _fcv_gpu_id
            await asyncio.sleep(2)
        raise HTTPException(504, f"fcv 加载超时（{LOAD_TIMEOUT}s），详见 fcv.log.stdout")


# ========== 主服务注册表心跳 ==========

def _heartbeat():
    try:
        loaded = _fcv_proc is not None and _fcv_proc.poll() is None and _fcv_ready()
        vram_mb = _query_vram_mb() if loaded else 0
        requests.post(
            f"{_main_service_url}/services/heartbeat",
            json={
                "service_id": SERVICE_ID,
                "model_loaded": loaded,
                "vram_used_mb": vram_mb,
                "last_used_time": _last_used,
                "gpu_id": _fcv_gpu_id,  # 未加载时为 None：空闲服务不占任何卡
                "host": FCV_HOST,
                # 必须上报 supervisor 的 8319：主服务的 /model/unload 驱逐
                # 与手动卸载都打到这个端口（8318 是 fcv 本体，无此端点）
                "port": SIDECAR_PORT,
            },
            timeout=5, verify=False,
        )
    except Exception as e:
        print(f"[fcv-supervisor] 心跳上报失败（下一轮重试）: {e}", flush=True)


async def _background_loop():
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        # 心跳
        await asyncio.to_thread(_heartbeat)
        # 空闲卸载
        global _last_used
        if (_fcv_proc is not None and _fcv_proc.poll() is None
                and _last_used is not None
                and time.time() - _last_used > IDLE_TIMEOUT):
            # 与加载互斥：trylock 拿不到说明正在加载/生成，跳过本轮
            if _load_lock.locked():
                print("[fcv-supervisor] 空闲卸载跳过：加载/生成进行中", flush=True)
            else:
                await asyncio.to_thread(_kill_fcv, f"空闲超过 {IDLE_TIMEOUT}s")


# ========== FastAPI 端点 ==========

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _heartbeat_task, _main_service_url, _fcv_proc, _fcv_gpu_id
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    # supervisor 重启后收编外部拉起的旧 fcv 进程（避免双拉起）
    try:
        out = subprocess.run(["pgrep", "-f", "faster_cosyvoice.server.cli"],
                             capture_output=True, text=True, timeout=5)
        old_pids = [int(x) for x in out.stdout.split()]
    except Exception:
        old_pids = []
    if old_pids:
        # 杀旧的，让懒加载统一从 supervisor 走
        print(f"[fcv-supervisor] 收编旧 fcv 进程（杀掉后懒加载重建）: {old_pids}", flush=True)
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
        _fcv_proc = None
        _fcv_gpu_id = None

    # 注册（心跳自带自动注册，这里只是让注册尽早发生）
    for attempt in range(3):
        try:
            requests.post(
                f"{_main_service_url}/services/register",
                json={"service_id": SERVICE_ID, "port": SIDECAR_PORT,
                      "host": FCV_HOST, "gpu_id": None},  # supervisor 不占卡
                timeout=5, verify=False,
            )
            print(f"[fcv-supervisor] 已注册到主服务 (指向 {FCV_URL})", flush=True)
            break
        except Exception as e:
            print(f"[fcv-supervisor] 注册失败（重试 {attempt + 1}/3）: {e}", flush=True)
            await asyncio.sleep(2)

    _heartbeat_task = asyncio.create_task(_background_loop())
    yield

    if _heartbeat_task:
        _heartbeat_task.cancel()
    if _fcv_proc is not None and _fcv_proc.poll() is None:
        await asyncio.to_thread(_kill_fcv, "supervisor 停止")
    try:
        requests.post(
            f"{_main_service_url}/services/unregister",
            json={"service_id": SERVICE_ID},
            timeout=5, verify=False,
        )
        print("[fcv-supervisor] 已从主服务注销", flush=True)
    except Exception:
        pass


app = FastAPI(title="Faster CosyVoice 懒加载监管服务", lifespan=lifespan)


@app.get("/health")
async def health():
    """supervisor 存活探测。fcv 本体状态看 /status。"""
    return {"status": "ok", "fcv_running": _fcv_proc is not None and _fcv_proc.poll() is None,
            "fcv_ready": _fcv_ready()}


@app.get("/status")
async def status():
    return {
        "fcv_running": _fcv_proc is not None and _fcv_proc.poll() is None,
        "fcv_ready": _fcv_ready(),
        "gpu_id": _fcv_gpu_id,
        "last_used": _last_used,
        "idle_seconds": int(time.time() - _last_used) if _last_used else None,
        "vram_used_mb": _query_vram_mb(),
    }


@app.post("/generate")
async def generate(request: dict):
    """透明转发到 fcv 本体 /v1/audio/speech，必要时先冷启动加载。

    请求/响应体与 fcv 原生 OpenAI 接口一致（JSON in → WAV bytes out）。
    """
    await ensure_loaded()
    try:
        resp = await asyncio.to_thread(
            requests.post, f"{FCV_URL}/v1/audio/speech", json=request, timeout=600)
    except requests.Timeout:
        raise HTTPException(504, "fcv 生成超时（600s）")
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, f"fcv 服务错误: {resp.text[:300]}")
    return Response(content=resp.content, media_type=resp.headers.get("content-type", "audio/wav"))


@app.post("/model/unload")
async def model_unload():
    """OOM 驱逐链路：真实卸载（杀 fcv 进程树，释放整卡）。"""
    global _fcv_proc
    if _fcv_proc is None or _fcv_proc.poll() is not None:
        return {"success": True, "detail": "fcv 本就未加载"}
    async with _load_lock:
        if _fcv_proc is not None and _fcv_proc.poll() is None:
            await asyncio.to_thread(_kill_fcv, "OOM 驱逐")
    # 立即补发心跳：不等 60s 周期，注册表/设备页马上翻成"未加载"
    await asyncio.to_thread(_heartbeat)
    return {"success": True, "detail": "fcv 已卸载"}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=SIDECAR_PORT, log_level="info")
