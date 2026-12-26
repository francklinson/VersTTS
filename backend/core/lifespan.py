#!/usr/bin/env python3
"""
FastAPI 应用生命周期管理
"""

import os
import sys
import gc
import time
import asyncio
import fcntl
import signal
from contextlib import asynccontextmanager

import torch
from fastapi import FastAPI

from backend.logger_config import OperationLogger, system_logger
from backend.config import models, PROJECT_ROOT, ensure_directories
from backend.core.memory_utils import cleanup_memory, get_gpu_memory_info, get_gpu_hardware_info
from backend.core.concurrency import initialize_concurrency, shutdown_concurrency
from backend.core.model_manager import model_manager

# 单实例锁：确保同一时刻只有一个 VersTTS 主进程能完成启动。
# 防止手动重复拉起 / restart 过快时第二个进程在 bind 成功前就误改任务状态。
_SINGLE_INSTANCE_LOCK_FILE = os.path.join(PROJECT_ROOT, "run", "instance.lock")
_single_instance_lock_handle = None


# ========== 信号捕获：记录主进程被什么信号终止 ==========
# 目的：上次（08-25）主进程被杀时 lifespan shutdown 没机会执行，日志直接断档，
#       无法区分是 kill -9 / OOM-killer / 人工 kill 还是正常 stop。
#       此模块在 startup 阶段用 signal.signal 注册处理器，捕获 SIGTERM/SIGINT/SIGHUP，
#       在 handler 里记录信号名 + 时间，并读 /proc/self/status 辅助判断，写入 app.log。
#
# 限制：SIGKILL(9) 与 SIGSEGV 等不可捕获信号仍无法记录（OS 限制）。
#       但 kill -9 的特征是「连信号日志都没有」——配合本模块即可反推：
#       有信号记录 → 可捕获信号触发的关闭；无信号记录但进程消失 → SIGKILL/OOM/断电。
#
# 关于「发送者 PID」：Python 标准 signal.signal 的 handler 签名为 (signum, frame)，
#       不暴露 siginfo_t（拿不到 si_pid）。曾尝试用 ctypes sigaction+SA_SIGINFO，
#       但 ctypes 回调 ABI 无法可靠解析 siginfo 指针（跨 Python/平台版本不稳定），
#       故仅记录信号本身与进程现场，不记录发送者 PID——这是可捕获与不可捕获信号的
#       区分需求，已足够定位「硬停」根因。
#
# 捕获到的信号信息（最近一次），供 shutdown 阶段读取判断关闭诱因。
_last_signal_info = {"signo": None, "signame": None, "timestamp": None}

# 需要捕获的信号：常见"人工/系统主动终止"信号。
#   SIGTERM: kill 默认信号 / systemd stop / start_server.sh stop
#   SIGINT:  Ctrl+C
#   SIGHUP:  终端断开 / nohup 未生效时
_HANDLED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def _signal_name(signo: int) -> str:
    """信号编号 → 可读名称（如 15 → 'SIGTERM'）。"""
    try:
        return signal.Signals(signo).name
    except (ValueError, AttributeError):
        return f"SIG({signo})"


def _read_proc_status_hint() -> str:
    """读取 /proc/self/status 中与信号相关的辅助信息，用于现场诊断。

    SigQ 字段格式：SigQ: <current>/<max>，反映待处理信号队列；SigPnd/SigBlk
    可帮助判断是否有被阻塞的信号。失败返回空串（不影响主流程）。
    """
    try:
        with open("/proc/self/status", "r") as f:
            hits = [line.strip() for line in f
                    if line.startswith(("SigQ:", "SigPnd:", "SigBlk:"))]
        return " | ".join(hits) if hits else ""
    except Exception:
        return ""


def _install_signal_handlers() -> None:
    """用 signal.signal 注册信号处理器，记录收到的信号名与时间。

    关键：本函数在 uvicorn 的 lifespan.startup 阶段执行，此时 uvicorn 已通过
    capture_signals() 把 SIGTERM/SIGINT 覆盖成它自己的 handle_exit。signal.signal
    返回的就是 uvicorn 的 handle_exit（绑定方法），我们保存并在记录日志后链式
    调用它，确保 uvicorn 的优雅关闭（should_exit=True）仍能正常触发——
    只是在触发前先把「死亡现场」落盘。

    handler 行为：记录日志 → 调用前一任 handler（uvicorn.handle_exit）→
    uvicorn 进入优雅关闭流程 → lifespan shutdown 段读到 _last_signal_info 记录诱因。
    """
    # 保存 uvicorn 已注册的 handler，链式调用以保留其优雅关闭逻辑。
    _prev_handlers = {}

    def _handler(signo, frame):
        try:
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            name = _signal_name(signo)
            _last_signal_info.update(signo=signo, signame=name, timestamp=ts)
            hint = _read_proc_status_hint()
            # 立即落盘一条醒目日志（即便后续 shutdown 失败也有现场）。
            # 关键词用「死亡现场」便于事后 grep 定位。
            system_logger.critical(
                f"【信号捕获·死亡现场】收到 {name}({signo}) | 时间={ts} | "
                f"PID={os.getpid()} | {hint} | "
                f"将触发优雅关闭（若无后续【服务关闭】日志且进程消失，则为 SIGKILL/OOM）"
            )
        except Exception as exc:
            # handler 里绝不能抛异常，否则信号处理链断裂。
            system_logger.error(f"【信号捕获】handler 记录失败: {exc}")
        # 链式调用前一任 handler（uvicorn 的 handle_exit），保留其优雅关闭触发。
        prev = _prev_handlers.get(signo)
        if callable(prev):
            try:
                prev(signo, frame)
            except Exception as exc:
                system_logger.error(f"【信号捕获】链式调用前一任 handler 失败: {exc}")

    for sig in _HANDLED_SIGNALS:
        try:
            # signal.signal 返回当前（uvicorn 注册的）handler，存起来以便链式调用。
            _prev_handlers[sig] = signal.signal(sig, _handler)
        except (ValueError, OSError) as exc:
            # 非主线程注册会失败；仅告警不阻断启动。
            system_logger.warning(f"【信号捕获】注册 {_signal_name(sig)} 失败: {exc}")
    system_logger.info(
        f"【信号捕获】已注册信号处理器: {', '.join(_signal_name(s) for s in _HANDLED_SIGNALS)} "
        f"(记录信号名+时间；链式调用 uvicorn 优雅关闭；SIGKILL 不可捕获)")


def _acquire_single_instance_lock() -> bool:
    """尝试获取单实例锁（非阻塞 flock）。成功返回 True，已被占用返回 False。

    flock 在进程退出时由内核自动释放（即使被 kill -9），不会产生僵尸锁文件，
    因此无需像 PID 文件那样清理。此处为尽力而为的加固：若连锁文件都无法打开
    （如残留 root 属主文件被非 root 进程打开），仅告警并放行，不阻塞合法启动——
    任务状态恢复的安全性已由"恢复逻辑移出 import、改在 lifespan 调用"保证。
    """
    global _single_instance_lock_handle
    try:
        _single_instance_lock_handle = open(_SINGLE_INSTANCE_LOCK_FILE, "w")
        # LOCK_EX | LOCK_NB：排他锁 + 非阻塞。拿不到立即返回 False，不等待。
        fcntl.flock(_single_instance_lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (BlockingIOError,):
        # 锁已被占用——已有实例在跑。
        if _single_instance_lock_handle is not None:
            try:
                _single_instance_lock_handle.close()
            except Exception:
                pass
            _single_instance_lock_handle = None
        return False
    except (OSError, IOError) as e:
        # 打开/上锁文件本身失败（如权限问题），无法做单实例保护，放行并告警。
        system_logger.warning(f"【单实例锁】锁文件无法打开({e})，跳过单实例保护（不影响启动）")
        if _single_instance_lock_handle is not None:
            try:
                _single_instance_lock_handle.close()
            except Exception:
                pass
            _single_instance_lock_handle = None
        return True


def _release_single_instance_lock():
    """释放单实例锁（进程退出时调用）。"""
    global _single_instance_lock_handle
    if _single_instance_lock_handle is not None:
        try:
            fcntl.flock(_single_instance_lock_handle, fcntl.LOCK_UN)
            _single_instance_lock_handle.close()
        except Exception:
            pass
        _single_instance_lock_handle = None


def _audiocpp_process_vram_mb() -> int:
    """按进程名 audiocpp_server 查 nvidia-smi 显存占用（系统级视角，MB）。

    audiocpp_server 不是 Python 进程，无法用 query_self_vram_mb（按 PID/子进程）；
    遍历全部 compute-apps，把 cmdline 含 audiocpp_server 的 PID 的显存累加。
    查询失败返回 0。
    """
    import subprocess
    import psutil
    try:
        target_pids = set()
        for p in psutil.process_iter(["pid", "name"]):
            try:
                if "audiocpp_server" in (p.info["name"] or ""):
                    target_pids.add(p.info["pid"])
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if not target_pids:
            return 0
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
                if int(parts[0]) in target_pids:
                    total += int(parts[1])
            except ValueError:
                continue
        return total
    except Exception:
        return 0


def get_preload_models():
    """从环境变量获取预加载模型配置"""
    preload_config = os.environ.get('PRELOAD_MODELS', '')

    if not preload_config or preload_config.lower() == 'none':
        return []

    if preload_config.lower() == 'all':
        return ['qwen3tts_base', 'qwen3tts_custom', 'qwen3tts_design', 'voxcpm']

    # 解析逗号分隔的列表
    return [m.strip() for m in preload_config.split(',') if m.strip()]


def _register_all_models():
    """向 ModelManager 注册主进程内所有模型

    多卡化后，已实现的本地引擎通过 gpu_allocator 指定各自物理卡号，
    使心跳/驱逐按真实卡号对齐。未实现引擎（chattts/f5tts/openvoice/fireredtts）
    不传 gpu_id，回退全局 GPU_ID。
    """
    # 已拆独立子服务的引擎（voxcpm/qwen3tts/dotstts/indextts）由各自微服务
    # 自行注册心跳，不再在主进程注册。未实现引擎仍留主进程。
    model_manager.register("chattts", "ChatTTS", 1500)
    model_manager.register("f5tts", "F5-TTS", 1500)
    model_manager.register("openvoice", "OpenVoice V1", 1500)
    model_manager.register("openvoice_v2", "OpenVoice V2", 1500)
    model_manager.register("fireredtts2", "FireRedTTS2", 2000)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    init_start_time = time.time()

    system_logger.info("=" * 80)
    system_logger.info("【服务启动】初始化应用生命周期")
    system_logger.info("=" * 80)

    # ========== 信号捕获 ==========
    # 尽早注册，确保 lifespan 后续阶段（含单实例锁失败 raise）也能被信号记录覆盖。
    _install_signal_handlers()

    # ========== 单实例锁 ==========
    # uvicorn 在 lifespan 之前已成功 bind 端口，但 restart 过快时上一个进程可能
    # 还没完全退出、端口被短暂双重占用，或有人手动裸拉第二个进程。此锁是最后一道
    # 防线：拿不到锁说明已有实例持有，本进程立即退出，绝不触碰任务状态。
    if not _acquire_single_instance_lock():
        system_logger.error(
            "【单实例锁】检测到另一 VersTTS 主进程已在运行，本进程拒绝启动以避免重复恢复任务。"
            "如确认无实例在跑，请先 stop 再 start。"
        )
        # 直接 raise 让 uvicorn 终止本进程；不走后续 startup，也不会误改任务。
        raise RuntimeError("另一个 VersTTS 主进程实例已在运行，拒绝重复启动")

    # ========== 恢复中断任务 ==========
    # 只有成功拿到单实例锁的进程才有资格恢复任务：此时可确认上一轮实例已退出、
    # 端口已归本进程所有，把残留的 processing 任务标记为 failed 是安全的。
    # 此调用绝不能放在模块 import 阶段（TaskQueue 构造里），否则失败的启动进程
    # 会误杀仍在第一个进程里运行的任务。
    from backend.task_queue import task_queue
    task_queue.recover_interrupted_tasks()
    # 若恢复时把 queued 任务重新入队了（进程重启会丢内存队列），需启动 worker
    # 来调度它们；否则这些任务要等到下一次新提交才会被处理。
    # 评审 2567602 #280：不直接访问私有 _pending_list（曾因恢复逻辑未入队而恒假，
    # 属不可达死代码），改用公开计数属性。
    if task_queue.pending_count:
        await task_queue.start()

    # 记录系统环境信息
    system_logger.info(f"【环境信息】Python版本: {sys.version}")
    system_logger.info(f"【环境信息】项目路径: {PROJECT_ROOT}")

    # 检查CUDA（用 nvidia-smi 获取硬件总览，避免 torch.cuda.is_available()
    # 在仅做信息展示时触发 CUDA 初始化/建立 context）
    hw = get_gpu_hardware_info()
    if hw["available"]:
        cuda_ver = hw.get("cuda_version") or "?"
        driver_ver = hw.get("driver_version") or "?"
        first = hw["gpus"][0]
        system_logger.info(
            f"【硬件信息】CUDA可用: {first['name']} (CUDA {cuda_ver}, 驱动 {driver_ver})")
        system_logger.info(f"【硬件信息】GPU数量: {hw['count']}")
        for i, g in enumerate(hw["gpus"]):
            system_logger.info(
                f"【硬件信息】GPU{i}: 总显存 {g['total_gb']:.2f}GB, "
                f"已用 {g['used_gb']:.2f}GB, 空闲 {g['free_gb']:.2f}GB")
    else:
        system_logger.warning("【硬件信息】CUDA不可用,将使用CPU模式")

    # 创建输出目录
    ensure_directories()
    system_logger.info(f"【目录初始化】完成")

    # 初始化并发控制系统
    await initialize_concurrency()

    # 记录配置信息
    OperationLogger.log_config_load("CORS配置", "成功", "允许所有来源")
    OperationLogger.log_config_load("FastAPI配置", "成功", f"版本: {app.version}")
    OperationLogger.log_config_load("并发控制", "成功", "GPU锁+限流器+任务队列")

    # ========== 模型管理初始化 ==========
    _register_all_models()
    model_manager.register_to_main_service()
    await model_manager.start_idle_check()
    await model_manager.start_heartbeat()
    system_logger.info("【模型管理】ModelManager 已启动（按需加载 + 空闲超时卸载）")

    # ========== 预加载模型（可选） ==========
    preload_models = get_preload_models()

    if preload_models:
        # voxcpm/qwen3tts 已拆独立子服务，主进程不再预加载。预加载走
        # PRELOAD_<大写服务名>=1 环境变量（PRELOAD_VOXCPM / PRELOAD_QWEN3TTS...），
        # 由各服务的 supervisor 启动时统一实现（backend/core/service_supervisor.py）。
        _legacy = [m for m in preload_models
                   if m in ("qwen3tts_base", "qwen3tts_custom", "qwen3tts_design", "voxcpm")]
        if _legacy:
            system_logger.warning(
                f"【模型预加载】{', '.join(_legacy)} 已拆独立子服务，"
                f"请改用 ./start_server.sh start-voxcpm / start-qwen3tts（PRELOAD_* 环境变量）预加载"
            )
        preload_models = [m for m in preload_models if m not in _legacy]

        if preload_models:
            system_logger.info("=" * 80)
            system_logger.info(f"【模型预加载】配置: {', '.join(preload_models)}（无可预加载项则忽略）")
            system_logger.info("=" * 80)

        # 显示预加载后的显存状态
        if torch.cuda.is_available():
            mem_after = get_gpu_memory_info()
            system_logger.info(f"【模型预加载】预加载后显存使用: {mem_after['allocated']:.2f} GB")

        system_logger.info("=" * 80)
    else:
        system_logger.info("【模型预加载】已禁用（按需加载模式）")

    init_duration = time.time() - init_start_time
    OperationLogger.log_init_complete(init_duration, "成功")

    # ========== audio.cpp 服务心跳代理 ==========
    # audiocpp_server（ggml 单二进制，8390）自身不会向 /services/heartbeat 上报
    # （它不是本项目的 *_service.py，无心跳客户端代码），设备管理页因此看不到
    # GPU3 上是哪个服务在占显存。由主服务代为上报：轮询其 /v1/models 的
    # loaded/device 字段 + nvidia-smi 按进程查显存，写入服务注册表。
    async def _audiocpp_heartbeat_loop():
        import aiohttp
        from backend.config import AUDIOCPP_HOST, AUDIOCPP_PORT
        from backend.routers.services import _service_registry

        base = f"http://{AUDIOCPP_HOST}:{AUDIOCPP_PORT}"
        while True:
            try:
                async with aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=5)) as session:
                    async with session.get(f"{base}/health") as resp:
                        alive = resp.status == 200
                    loaded_models, gpu_id, vram_mb = [], None, 0
                    if alive:
                        async with session.get(f"{base}/v1/models") as resp:
                            models = (await resp.json()).get("data", [])
                        loaded_models = [m["id"] for m in models if m.get("loaded")]
                        devs = {str(m.get("device")) for m in models if m.get("loaded")}
                        gpu_id = next(iter(devs), None) if len(devs) == 1 else None

                    if alive:
                        # 显存按 audiocpp_server 进程查 nvidia-smi（系统级视角）
                        vram_mb = await asyncio.to_thread(
                            _audiocpp_process_vram_mb)
                        _service_registry["audiocpp"] = {
                            "host": AUDIOCPP_HOST,
                            "port": AUDIOCPP_PORT,
                            "gpu_id": gpu_id,
                            "model_loaded": bool(loaded_models),
                            "current_version": ", ".join(loaded_models) or None,
                            "vram_used_mb": vram_mb,
                            "last_used_time": time.time(),
                            # None = 无空闲卸载（ggml 服务端自带 max_loaded_models
                            # LRU 轮换与 idle_unload_ms），设备页不显示倒计时。
                            "idle_timeout": None,
                            "last_heartbeat": time.time(),
                        }
                    else:
                        # 服务不在线：清注册表条目，避免设备页显示僵尸服务
                        _service_registry.pop("audiocpp", None)
            except asyncio.CancelledError:
                break
            except Exception:
                # 轮询失败（服务没起/网络抖动）：静默，下轮重试；清僵尸条目
                from backend.routers.services import _service_registry as _reg
                _reg.pop("audiocpp", None)
            await asyncio.sleep(60)

    audiocpp_hb_task = asyncio.create_task(_audiocpp_heartbeat_loop())
    system_logger.info("【服务心跳】audio.cpp 代理心跳已启动（间隔 60s）")

    # ========== P3 Registry v2 对账循环 ==========
    # 每 30s：心跳超龄(>180s) → stale（不再是驱逐候选）；stale 超 600s → 清除+事件。
    # 每 10 分钟：随机抽 3 个 loaded 服务做 /health 主动探测，失败转 stale。
    # 僵尸条目清除从「只有 audiocpp 有」变成全体默认（设计文档 §2.2a）。
    from backend.core.cluster import registry as _registry_v2

    async def _registry_reconcile_loop():
        import aiohttp
        # standalone 服务守护（设计外补充，运维层）：audiocpp-live 双实例无 supervisor
        # 无心跳客户端，掉线只有主服务能感知。对账循环顺带做 /health 巡检，
        # 掉线超过 2 轮（约 90s，防瞬时抖动误重启）自动调 start_server.sh 拉起。
        # 评审 2567602 #455：standalone 守护巡检已随 audiocpp-live 下架移除，
        # 残留的 _catalog 导入与 _standalone_down 死代码一并清理

        while True:
            try:
                events = await asyncio.to_thread(_registry_v2.reconcile_tick)
                if events:
                    system_logger.info(f"【注册表对账】{events} 个状态变更（详见 /cluster/events）")
                # 主动探测（每 10 分钟一轮，与对账共用循环省一个任务）
                now = time.time()
                if now - _registry_v2._last_probe_ts >= 600:
                    _registry_v2._last_probe_ts = now
                    for sid in await asyncio.to_thread(_registry_v2.probe_candidates):
                        info = _registry_v2.get(sid)
                        if not info:
                            continue
                        host, port = info.get("host", "127.0.0.1"), info.get("port", 0)
                        try:
                            async with aiohttp.ClientSession(
                                    timeout=aiohttp.ClientTimeout(total=5)) as session:
                                async with session.get(
                                        f"http://{host}:{port}/health") as resp:
                                    if resp.status != 200:
                                        raise RuntimeError(f"status {resp.status}")
                        except Exception as e:
                            system_logger.warning(f"【注册表探测】{sid} /health 失败: {e} → stale")
                            await asyncio.to_thread(_registry_v2.probe_fail, sid)

                # ---- standalone 守护巡检 ----
                # （2026-12-21 同传下架：audiocpp-live 双实例随 simulst 一并移除，
                #   剩余 standalone audiocpp 主实例人工管理不自动拉起——暂无守护对象。
                #   （standalone 守护巡检已下架；新增 standalone 条目需守护时在此恢复巡检体）
            except asyncio.CancelledError:
                break
            except Exception as e:
                system_logger.warning(f"【注册表对账】循环异常: {e}")
            await asyncio.sleep(30)

    registry_reconcile_task = asyncio.create_task(_registry_reconcile_loop())
    system_logger.info("【注册表对账】Registry v2 对账循环已启动（30s 对账 / 10min 主动探测）")

    # outputs/ 目录定时清理：默认关闭，保留所有生成的音频文件。
    # 如需恢复自动清理（每小时清理 24h 前文件），将 ENABLE_OUTPUTS_CLEANUP 改为 True。
    ENABLE_OUTPUTS_CLEANUP = False
    cleanup_task = None
    if ENABLE_OUTPUTS_CLEANUP:
        async def _outputs_cleanup_loop():
            from backend.core.audio_utils import cleanup_old_outputs
            while True:
                try:
                    await asyncio.sleep(3600)  # 每小时
                    cleanup_old_outputs(max_age_hours=24)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    system_logger.warning(f"【清理】定时清理任务出错: {e}")

        cleanup_task = asyncio.create_task(_outputs_cleanup_loop())
        system_logger.info("【清理】outputs/ 定时清理已启动（每1小时，清理24h前文件）")
    else:
        system_logger.info("【清理】outputs/ 定时清理已禁用（保留所有音频文件）")

    yield

    # 服务关闭
    system_logger.info("=" * 80)
    # 若关闭由捕获信号触发，记录诱因（区分正常 stop 与信号终止）。
    if _last_signal_info["signo"] is not None:
        system_logger.warning(
            f"【服务关闭】本次关闭由信号触发: {_last_signal_info['signame']}"
            f"({_last_signal_info['signo']}) 时间={_last_signal_info['timestamp']}"
        )
    else:
        system_logger.info("【服务关闭】正常关闭（非信号触发，可能为 uvicorn 主动退出）")
    system_logger.info("【服务关闭】正在清理资源...")

    # 停止 outputs 定时清理任务（仅在启用时）
    if cleanup_task is not None:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass

    # 停止 audio.cpp 代理心跳
    audiocpp_hb_task.cancel()
    try:
        await audiocpp_hb_task
    except asyncio.CancelledError:
        pass
    from backend.routers.services import _service_registry as _reg
    _reg.pop("audiocpp", None)

    # 停止注册表对账循环（评审 2567602 #462：此前创建后从未 cancel/await，
    # 退出阶段仍每 30s 写 registry.json，产生 pending task 告警且与注销顺序竞态）
    registry_reconcile_task.cancel()
    try:
        await registry_reconcile_task
    except asyncio.CancelledError:
        pass

    # 停止模型管理后台任务
    await model_manager.stop()

    # 从主服务注销
    model_manager.unregister_from_main_service()

    # 关闭并发控制系统
    await shutdown_concurrency()

    # 记录已加载的模型
    loaded_models = list(models.keys())
    if loaded_models:
        system_logger.info(f"【服务关闭】清理已加载模型: {', '.join(loaded_models)}")

    # 获取清理前的显存信息
    mem_before = get_gpu_memory_info()

    # 清理模型缓存
    for key, model in list(models.items()):
        try:
            del model
        except Exception as e:
            system_logger.warning(f"【服务关闭】清理模型 {key} 时出错: {e}")

    models.clear()

    # 强制垃圾回收和显存清理
    cleanup_memory(force_gc=True, empty_cache=True, synchronize=True)

    # 获取清理后的显存信息
    mem_after = get_gpu_memory_info()
    released = mem_before["allocated"] - mem_after["allocated"]

    system_logger.info(f"【服务关闭】显存释放: {released:.2f} GB")
    system_logger.info("【服务关闭】TTS服务已关闭")
    system_logger.info("=" * 80)

    # 释放单实例锁（进程正常退出时，允许下一个实例启动）
    _release_single_instance_lock()
