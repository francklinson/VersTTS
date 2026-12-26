#!/usr/bin/env python3
"""ACE-Music V1 Flash 懒加载监管服务（supervisor）。

ACE-Music（TimeDomain, 2026-12）：looped Qwen3.5-2B 语言模型（plan → ABC 乐谱
→ music token）+ 2B DiT（flow-matching）+ 卷积音频解码器 → 48kHz 立体声整曲。
WildSongBench 开源榜第一（6.582，压过 YuE2 的 6.494）。

与 higgs_tts3_service.py 同构的 supervisor 形态：ACE-Music 是外部原生服务
（Rust 二进制 acemusic serve 自管模型进程），supervisor 接管其生命周期：

  1. 懒加载：POST /generate 时若 acemusic serve 不在跑，先选一张空闲卡
     （≥18000MB），注入缓存重定向环境变量拉起，轮询 /api/identity 直到 200
     （模型加载在首次请求才触发，readiness 看 /api/info），再转发请求
  2. 空闲卸载：last_used 超过 IDLE_TIMEOUT(默认 900s) 杀进程树，释放整卡
  3. OOM 驱逐兼容：POST /model/unload 真实卸载（杀进程树）
  4. 注册表心跳：60s 上报 model_loaded / vram_used_mb / gpu_id

API 契约（ACE-Music 原生 HTTP，JSON in → 生成任务流）：
  POST /api/sessions {caption, lyrics, duration, seed, abc}
      → {"id", "status": "queued"}
  GET  /api/sessions/{id}/events?since=N（seq 翻页，每页 256）
      → {"events": [...], "status"}
  GET  /api/sessions/{id}/flac → 音频字节（−16 LUFS 48kHz 24bit 立体声）

本 supervisor 的 /generate 是长任务接口（主服务 task handler 用）：
  POST /generate {caption, lyrics, duration, seed, abc, format}
      → {"success", "audio_path", "duration", "session_id"}
  内部完成：提交 session → 轮询 events 到 complete/failed → 下载 flac 落盘。

三个部署坑（详见记忆 verstts-acemusic-deployment）：
  - ~/.cache/flashinfer、~/.triton/cache、~/.config/vllm 是 root 属主，
    须用 FLASHINFER_WORKSPACE_BASE / TRITON_CACHE_DIR / XDG_CONFIG_HOME /
    VLLM_CACHE_ROOT 全部重定向到项目内 cache 目录
  - 重启前必须先杀旧 serve（端口占用静默失败）
  - EngineCore 是孙进程，杀进程树须遍历（start_new_session + killpg）
"""

import asyncio
import os
import sys
import signal
import subprocess
import time
import uuid
from contextlib import asynccontextmanager

import requests
import uvicorn
from fastapi import FastAPI, HTTPException

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

SERVICE_ID = "acemusic"
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))
LOAD_TIMEOUT = int(os.environ.get("ACEMUSIC_LOAD_TIMEOUT", "120"))
NEEDED_MB = int(os.environ.get("ACEMUSIC_NEEDED_MB", "18000"))

# acemusic serve 本体地址（拉起后监听）
ACEMUSIC_HOST = os.environ.get("ACEMUSIC_HOST", "127.0.0.1")
ACEMUSIC_PORT = int(os.environ.get("ACEMUSIC_BODY_PORT", "8327"))
ACEMUSIC_URL = f"http://{ACEMUSIC_HOST}:{ACEMUSIC_PORT}"

# 部署位置
ACEMUSIC_BIN = os.environ.get(
    "ACEMUSIC_BIN", os.path.join(PROJECT_ROOT, "envs", "acemusic", "bin", "acemusic"))
ACEMUSIC_MODELS = os.environ.get(
    "ACEMUSIC_MODELS", os.path.join(PROJECT_ROOT, "models", "ACE-Music"))
ACEMUSIC_PYTHON = os.environ.get(
    "ACEMUSIC_PYTHON",
    os.path.join(PROJECT_ROOT, "envs", "acemusic", "src", ".venv", "bin", "python"))
ACEMUSIC_CACHE = os.environ.get(
    "ACEMUSIC_CACHE", os.path.join(PROJECT_ROOT, "envs", "acemusic", "cache"))
ACEMUSIC_SONGS = os.environ.get(
    "ACEMUSIC_SONGS", os.path.join(PROJECT_ROOT, "envs", "acemusic", "songs"))
ACEMUSIC_STDOUT = os.environ.get(
    "ACEMUSIC_STDOUT", os.path.join(PROJECT_ROOT, "logs", "services", "acemusic.log.stdout"))

# supervisor 自身地址
SIDECAR_PORT = int(os.environ.get("ACEMUSIC_SIDECAR_PORT", "8326"))

_main_service_url = None
_heartbeat_task = None

# ---- acemusic serve 进程状态 ----
_proc = None            # Popen（supervisor 拉起的 acemusic serve）
_gpu_id = None          # 当前占用的物理卡号
_last_used = None       # 最后一次成功生成的时间戳
_load_lock = asyncio.Lock()


# ========== 进程树归集与显存查询 ==========

def _collect_tree_pids(root_pid: int) -> list:
    pids = [root_pid]
    try:
        import psutil
        proc = psutil.Process(root_pid)
        for child in proc.children(recursive=True):
            pids.append(child.pid)
    except Exception as e:
        # 评审 2567603 #103：psutil 缺失/进程消失时不再静默——至少留排查线索
        print(f"[acemusic-supervisor] _collect_tree_pids 失败: {e}", flush=True)
    return pids


def _query_vram_mb() -> int:
    pids = _live_pids()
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
    except Exception as e:
        # 评审 2567603 #103：nvidia-smi 失败/超时不再静默
        print(f"[acemusic-supervisor] _query_vram_mb 失败: {e}", flush=True)
        return 0


def _live_pids() -> list:
    """归集 acemusic serve 进程树（含 engine/audio worker 孙进程）。"""
    global _proc
    if _proc is not None and _proc.poll() is None:
        return _collect_tree_pids(_proc.pid)
    try:
        out = subprocess.run(
            ["pgrep", "-f", f"acemusic serve.*--port {ACEMUSIC_PORT}"],
            capture_output=True, text=True, timeout=5)
        roots = [int(x) for x in out.stdout.split()]
        pids = list(roots)
        for r in roots:
            pids.extend(_collect_tree_pids(r))
        return pids
    except Exception as e:
        print(f"[acemusic-supervisor] _live_pids 失败: {e}", flush=True)
        return []


def _ready() -> bool:
    """acemusic HTTP 存活（模型加载状态另看 /api/info readiness）。"""
    try:
        r = requests.get(f"{ACEMUSIC_URL}/api/identity", timeout=3)
        return r.status_code == 200 and "acemusic" in r.text
    except Exception:
        return False


# ========== 模型加载就绪（等待 vLLM/DiT 三模型 warmup 完成） ==========

def _model_ready() -> bool:
    try:
        r = requests.get(f"{ACEMUSIC_URL}/api/info", timeout=5)
        if r.status_code != 200:
            return False
        return r.json().get("readiness") == "ready"
    except Exception:
        return False


_last_gpu_snapshot = None

def _pick_gpu():
    """加载前动态选卡（不 import torch，仅查空闲显存）。"""
    global _last_gpu_snapshot
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "gpu_picker", os.path.join(PROJECT_ROOT, "backend", "core", "gpu_picker.py"))
    picker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(picker)
    candidates = picker.parse_candidates()
    free, neighbors = picker.query_free_mb()
    _last_gpu_snapshot = dict(free)
    gpu = picker.pick_free_gpu("acemusic", NEEDED_MB, candidates)
    if gpu is None:
        return None
    print(f"[acemusic-supervisor] 选卡: 候选 {candidates} → GPU {gpu} "
          f"(空闲 {free.get(gpu, '?')}MB, 邻居 {neighbors.get(gpu, 0)}个, 需 {NEEDED_MB}MB)", flush=True)
    return gpu


def _spawn_serve(gpu_id: int):
    """拉起 acemusic serve（前台模式，进程树归 supervisor 管）。

    环境变量三件事：
      1. CUDA_VISIBLE_DEVICES 锁单卡
      2. ACEMUSIC_PYTHON 指向独立 uv venv（torch/vLLM 在里面）
      3. 缓存重定向绕开 root 属主的 ~/.cache/flashinfer 等（部署坑 #1）
    """
    global _proc, _gpu_id
    env = dict(os.environ)
    env["CUDA_VISIBLE_DEVICES"] = str(gpu_id)
    env["ACEMUSIC_PYTHON"] = ACEMUSIC_PYTHON
    cache = ACEMUSIC_CACHE
    os.makedirs(os.path.join(cache, ".cache", "flashinfer"), exist_ok=True)
    os.makedirs(os.path.join(cache, ".triton", "cache"), exist_ok=True)
    os.makedirs(os.path.join(cache, ".cache", "vllm"), exist_ok=True)
    os.makedirs(os.path.join(cache, ".config"), exist_ok=True)
    env["FLASHINFER_WORKSPACE_BASE"] = cache          # 注意：不是 FLASHINFER_WORKSPACE_DIR
    env["TRITON_CACHE_DIR"] = os.path.join(cache, ".triton", "cache")
    env["VLLM_CACHE_ROOT"] = os.path.join(cache, ".cache", "vllm")
    env["XDG_CONFIG_HOME"] = os.path.join(cache, ".config")
    env["HF_HUB_OFFLINE"] = "1"
    env.setdefault("TRANSFORMERS_OFFLINE", "1")

    cmd = [
        ACEMUSIC_BIN, "serve",
        "--models", ACEMUSIC_MODELS,
        "--out", ACEMUSIC_SONGS,
        "--port", str(ACEMUSIC_PORT),
    ]
    os.makedirs(os.path.dirname(ACEMUSIC_STDOUT), exist_ok=True)
    log_fp = open(ACEMUSIC_STDOUT, "a", buffering=1)
    _proc = subprocess.Popen(cmd, env=env, stdout=log_fp, stderr=subprocess.STDOUT,
                             start_new_session=True)
    _gpu_id = str(gpu_id)
    print(f"[acemusic-supervisor] 已拉起 acemusic serve (PID: {_proc.pid}, "
          f"GPU: {gpu_id}, 端口: {ACEMUSIC_PORT})", flush=True)


def _kill_serve(reason: str):
    """杀掉 acemusic serve 进程树（空闲卸载/OOM 驱逐/停服），释放整卡。"""
    global _proc, _gpu_id, _last_used
    if _proc is None or _proc.poll() is not None:
        _proc = None
        return
    pid = _proc.pid
    print(f"[acemusic-supervisor] 正在卸载 ACE-Music（{reason}）| PID: {pid}", flush=True)
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            _proc.terminate()
        except Exception:
            pass
    try:
        _proc.wait(timeout=30)
    except Exception:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            pass
        try:
            _proc.wait(timeout=10)
        except Exception:
            pass
    _proc = None
    _gpu_id = None
    _last_used = None
    for _ in range(20):
        if not _live_pids():
            break
        time.sleep(1)
    print(f"[acemusic-supervisor] ACE-Music 已卸载，显存已释放（{reason}）", flush=True)


async def ensure_loaded() -> str:
    """确保 acemusic serve 已就绪。不在跑则拉起（含选卡），返回当前 GPU 号。"""
    global _last_used
    async with _load_lock:
        if _proc is not None and _proc.poll() is None and _ready():
            _last_used = time.time()
            return _gpu_id
        if _proc is not None and _proc.poll() is None:
            pass  # 已有加载中的进程，等它
        else:
            if not os.path.isfile(ACEMUSIC_BIN):
                raise HTTPException(500, f"acemusic 二进制不存在: {ACEMUSIC_BIN}")
            if not os.path.isfile(os.path.join(ACEMUSIC_MODELS, "lm", "config.json")):
                raise HTTPException(
                    500, f"ACE-Music 权重不完整: {ACEMUSIC_MODELS}（缺 lm/config.json）")
            gpu = _pick_gpu()
            if gpu is None:
                free_desc = ""
                if _last_gpu_snapshot:
                    free_desc = "，当前各卡空闲: " + ", ".join(
                        f"GPU{g} {m//1024}GB" for g, m in sorted(_last_gpu_snapshot.items()))
                raise HTTPException(
                    503, f"显存不足：没有 GPU 满足 {NEEDED_MB//1024}GB 空闲{free_desc}。"
                         f"请联系管理员释放 GPU 显存，或稍后重试")
            _spawn_serve(gpu)
        # 轮询 /api/identity（HTTP 起来即返回；模型 warmup 在首次请求内完成）
        t0 = time.time()
        while time.time() - t0 < LOAD_TIMEOUT:
            if _proc is None or _proc.poll() is not None:
                raise HTTPException(500, "acemusic serve 进程意外退出，详见 acemusic.log.stdout")
            if _ready():
                _last_used = time.time()
                print(f"[acemusic-supervisor] acemusic serve 就绪 | 冷启动耗时 {time.time()-t0:.0f}s", flush=True)
                return _gpu_id
            await asyncio.sleep(3)
        raise HTTPException(504, f"acemusic serve 启动超时（{LOAD_TIMEOUT}s），详见 acemusic.log.stdout")


# ========== 生成流程（长任务，同步在线程池跑） ==========

def _generate_sync(caption: str, lyrics: str, duration: float, seed, abc: bool, fmt: str) -> dict:
    """提交 session → 轮询 events → 下载音频落盘。

    超时按 duration 动态放宽：实测 4090 上 30s 歌 ~64s、60s 歌 ~190s、
    300s 歌预计 ~15min（ABC 乐谱阶段是瓶颈，近似线性），按 duration*4+600s 兜底。
    """
    body = {
        "caption": caption,
        "lyrics": lyrics or "",
        "duration": max(0.08, min(float(duration or 60), 600)),
        "abc": bool(abc),
    }
    if seed is not None and str(seed).strip() != "":
        try:
            body["seed"] = int(seed)
        except (TypeError, ValueError):
            pass

    # 提交会话；模型 warmup 期间返回 503 "The models are warming up"，
    # 轮询等待就绪（vLLM + DiT 三模型加载实测 ~6 分钟）
    t_submit = time.time()
    while True:
        r = requests.post(f"{ACEMUSIC_URL}/api/sessions", json=body, timeout=30)
        if r.status_code == 200:
            break
        if r.status_code == 503 and time.time() - t_submit < 720:
            time.sleep(10)
            continue
        raise RuntimeError(f"提交会话失败: {r.status_code} {r.text[:300]}")
    sess = r.json()
    # 评审 2567603 高危：外部服务返回结构缺键时给出可诊断错误，不裸索引
    sid = (sess.get("id") if isinstance(sess, dict) else None)
    if not sid:
        raise RuntimeError(f"会话响应缺 id 字段: {str(sess)[:300]}")

    timeout = body["duration"] * 4 + 600
    t0 = time.time()
    since = 0
    last_status = None
    while time.time() - t0 < timeout:
        with requests.get(f"{ACEMUSIC_URL}/api/sessions/{sid}/events?since={since}",
                          timeout=15) as er:
            ed = er.json()
        events = ed.get("events") if isinstance(ed, dict) else None
        if events is None:
            raise RuntimeError(f"事件响应缺 events 字段: {str(ed)[:300]}")
        if events:
            since = events[-1]["seq"]
        last_status = ed.get("status", last_status)
        # 透传错误事件（服务端有时 status 先变 failed，事件里带 message）
        for e in events:
            if e.get("event") == "error":
                raise RuntimeError(f"生成失败: {e.get('message', '未知错误')}")
        if last_status in ("complete", "failed", "stopped"):
            break
        time.sleep(5)

    if last_status == "failed":
        raise RuntimeError("生成失败（session status=failed），详见 acemusic.log.stdout")
    if last_status != "complete":
        raise RuntimeError(f"生成超时或异常终止（status={last_status}，{time.time()-t0:.0f}s）")

    # 下载音频（默认 flac；48kHz 24bit 立体声，−16 LUFS）
    ext = "flac" if fmt in (None, "", "flac") else fmt
    audio_path = f"/tmp/acemusic_{uuid.uuid4().hex[:12]}.{ext}"
    with requests.get(f"{ACEMUSIC_URL}/api/sessions/{sid}/{ext}", timeout=120, stream=True) as ar:
        if ar.status_code != 200:
            raise RuntimeError(f"下载音频失败: {ar.status_code}")
        with open(audio_path, "wb") as f:
            for chunk in ar.iter_content(chunk_size=1 << 20):
                f.write(chunk)

    # 从会话元数据取时长
    duration_out = body["duration"]
    try:
        info = requests.get(f"{ACEMUSIC_URL}/api/sessions/{sid}", timeout=10).json()
        duration_out = info.get("options", {}).get("duration") or duration_out
    except Exception:
        pass

    return {"success": True, "audio_path": audio_path, "duration": round(duration_out, 2),
            "session_id": sid}


# ========== 主服务注册表心跳 ==========

def _heartbeat():
    try:
        loaded = _proc is not None and _proc.poll() is None and _ready()
        vram_mb = _query_vram_mb() if loaded else 0
        requests.post(
            f"{_main_service_url}/services/heartbeat",
            json={
                "service_id": SERVICE_ID,
                "model_loaded": loaded,
                "vram_used_mb": vram_mb,
                "last_used_time": _last_used,
                "gpu_id": _gpu_id if loaded else None,
                "host": ACEMUSIC_HOST,
                "port": SIDECAR_PORT,
            },
            timeout=5, verify=False,
        )
    except Exception as e:
        print(f"[acemusic-supervisor] 心跳上报失败（下一轮重试）: {e}", flush=True)


_inflight = 0  # 评审 2567603 高危：生成在 to_thread 中运行，_load_lock 已释放，
               # 单靠 locked() 判守卫会让长歌曲生成期间被空闲卸载误杀。
               # 与 service_supervisor 同模式：转发在途 +1/-1，计数归零才允许卸载。

async def _background_loop():
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        await asyncio.to_thread(_heartbeat)
        global _last_used
        if (_proc is not None and _proc.poll() is None
                and _last_used is not None
                and time.time() - _last_used > IDLE_TIMEOUT):
            if _inflight > 0:
                print("[acemusic-supervisor] 空闲卸载跳过："
                      f"{_inflight} 个生成在途", flush=True)
            elif _load_lock.locked():
                print("[acemusic-supervisor] 空闲卸载跳过：加载进行中", flush=True)
            else:
                await asyncio.to_thread(_kill_serve, f"空闲超过 {IDLE_TIMEOUT}s")


# ========== FastAPI 端点 ==========

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 评审 2567603 高危：下方收编旧进程分支的 _proc/_gpu_id 赋值缺 global 声明，
    # 是无效的局部赋值——全局重置从未生效
    global _heartbeat_task, _main_service_url, _proc, _gpu_id
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    # 收编旧进程（重启后残留的 acemusic serve），避免端口冲突静默失败
    try:
        out = subprocess.run(
            ["pgrep", "-f", f"acemusic serve.*--port {ACEMUSIC_PORT}"],
            capture_output=True, text=True, timeout=5)
        old_pids = [int(x) for x in out.stdout.split()]
    except Exception:
        old_pids = []
    if old_pids:
        print(f"[acemusic-supervisor] 收编旧 acemusic serve 进程: {old_pids}", flush=True)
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
        _proc = None
        _gpu_id = None

    for attempt in range(3):
        try:
            requests.post(
                f"{_main_service_url}/services/register",
                json={"service_id": SERVICE_ID, "port": SIDECAR_PORT,
                      "host": ACEMUSIC_HOST, "gpu_id": None},
                timeout=5, verify=False,
            )
            print(f"[acemusic-supervisor] 已注册到主服务 (supervisor: {SIDECAR_PORT})", flush=True)
            break
        except Exception as e:
            print(f"[acemusic-supervisor] 注册失败（重试 {attempt + 1}/3）: {e}", flush=True)
            await asyncio.sleep(2)

    _heartbeat_task = asyncio.create_task(_background_loop())
    yield

    if _heartbeat_task:
        _heartbeat_task.cancel()
    if _proc is not None and _proc.poll() is None:
        await asyncio.to_thread(_kill_serve, "supervisor 停止")
    try:
        requests.post(
            f"{_main_service_url}/services/unregister",
            json={"service_id": SERVICE_ID},
            timeout=5, verify=False,
        )
        print("[acemusic-supervisor] 已从主服务注销", flush=True)
    except Exception:
        pass


app = FastAPI(title="ACE-Music 懒加载监管服务", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "ok", "serve_running": _proc is not None and _proc.poll() is None,
            "serve_ready": _ready(), "model_ready": _model_ready()}


@app.get("/model/status")
async def model_status():
    # 评审 2567603 #500：query_self_vram_mb 导入后未使用（实际调用 _query_vram_mb），删除
    loaded = _proc is not None and _proc.poll() is None and _ready()
    return {"model_loaded": loaded, "vram_mb": _query_vram_mb() if loaded else 0,
            "gpu_id": _gpu_id, "readiness": "ready" if _model_ready() else "warming"}


@app.post("/model/unload")
async def model_unload():
    """OOM 驱逐链路：真实卸载（杀 acemusic serve 进程树，释放整卡）。"""
    global _proc
    if _proc is None or _proc.poll() is not None:
        return {"success": True, "message": "ACE-Music 本就未加载"}
    async with _load_lock:
        if _proc is not None and _proc.poll() is None:
            await asyncio.to_thread(_kill_serve, "OOM 驱逐")
    await asyncio.to_thread(_heartbeat)
    return {"success": True, "message": "ACE-Music 已卸载"}


@app.post("/generate")
async def generate(request: dict):
    """长任务生成入口：内部完整跑完一个 session 并落盘音频。

    参数：caption（风格结构化描述）、lyrics（带段落标记歌词）、
    duration（秒，≤600）、seed、abc（是否先写乐谱，默认 true）、format（flac/wav/mp3）。
    返回 audio_path（服务器本地路径）。
    """
    caption = (request.get("caption") or "").strip()
    if not caption:
        raise HTTPException(400, "caption 不能为空")
    lyrics = (request.get("lyrics") or "").strip()
    if not lyrics:
        raise HTTPException(400, "lyrics 不能为空")
    try:
        duration = float(request.get("duration") or 60)
    except (TypeError, ValueError):
        duration = 60.0
    if not (0.08 <= duration <= 600):
        raise HTTPException(400, "duration 须在 0.08–600 秒")
    abc = request.get("abc", True)
    fmt = (request.get("format") or "flac").lower()
    if fmt not in ("flac", "wav", "mp3"):
        raise HTTPException(400, "format 仅支持 flac/wav/mp3")

    global _inflight
    await ensure_loaded()
    # 评审 2567603 #545：原 _last_used = time.time() 在本函数未声明 global，
    # 只创建局部变量（全局刷新由 _run 的 finally 正确完成）——删除误导性冗余行
    _inflight += 1

    def _run():
        global _last_used
        try:
            return _generate_sync(caption, lyrics, duration,
                                  request.get("seed"), abc, fmt)
        finally:
            _last_used = time.time()

    try:
        result = await asyncio.to_thread(_run)
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    finally:
        _inflight -= 1
    return result


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=SIDECAR_PORT, log_level="info")
