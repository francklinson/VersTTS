#!/usr/bin/env python3
"""
任务队列模块
支持多用户后台排队、异步执行、任务记录管理
"""

import os
import json
import asyncio
import uuid
import heapq
from typing import Dict, List, Optional, Callable, Any
from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from pathlib import Path
import threading
import time

from backend.logger_config import system_logger
from backend.config import OUTPUTS_DIR
from backend.event_bus import task_event_bus

# 定时自动清理开关（模块级配置，从环境变量读取）。默认关闭：保留所有任务记录与音频文件，
# 避免「记录在、文件没了」的撕裂，也避免误删用户想保留的历史。设 ENABLE_TASK_CLEANUP=1 启用。
ENABLE_TASK_CLEANUP = os.environ.get("ENABLE_TASK_CLEANUP", "0") == "1"


class ThreadSafeProgressUpdater:
    """线程安全的进度更新器，用于在线程池中更新任务进度"""

    def __init__(self):
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._callbacks: List[tuple] = []
        self._lock = threading.Lock()

    def set_loop(self, loop: asyncio.AbstractEventLoop):
        """设置事件循环"""
        self._loop = loop
        # 处理积压的回调
        with self._lock:
            pending = self._callbacks[:]
            self._callbacks.clear()
        for callback, args, kwargs in pending:
            self._call_in_loop(callback, args, kwargs)

    def _call_in_loop(self, callback, args, kwargs):
        """在事件循环中调用回调"""
        if self._loop and self._loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(
                    self._async_callback(callback, args, kwargs),
                    self._loop
                )
            except Exception as e:
                system_logger.warning(f"【进度更新】调度回调失败: {e}")
        else:
            with self._lock:
                self._callbacks.append((callback, args, kwargs))

    async def _async_callback(self, callback, args, kwargs):
        """异步执行回调"""
        try:
            callback(*args, **kwargs)
        except Exception as e:
            system_logger.warning(f"【进度更新】执行回调失败: {e}")

    def update_progress(self, callback, *args, **kwargs):
        """线程安全地调用进度更新回调"""
        self._call_in_loop(callback, args, kwargs)


# 全局线程安全进度更新器
progress_updater = ThreadSafeProgressUpdater()


class TaskStatus(Enum):
    """任务状态"""
    PENDING = "pending"         # 等待中
    QUEUED = "queued"           # 已入队
    PROCESSING = "processing"   # 执行中
    COMPLETED = "completed"     # 已完成
    FAILED = "failed"           # 失败
    CANCELLED = "cancelled"     # 已取消
    RETRIED = "retried"         # 已被重试（指向新任务）


@dataclass
class TaskRecord:
    """任务记录"""
    task_id: str
    user_id: str                    # 用户标识（会话ID或用户ID）
    model: str                      # TTS模型
    mode: str                       # 生成模式
    text: str                       # 合成文本
    params: Dict[str, Any]          # 其他参数
    status: str = "pending"
    priority: int = 0               # 优先级（数字越小优先级越高）
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    audio_file: Optional[str] = None
    audio_url: Optional[str] = None
    error_message: Optional[str] = None
    error_code: Optional[str] = None  # 失败类型码（如 AUDIO_VERIFY_FAILED），便于前端区分可重试失败
    progress: int = 0               # 进度百分比
    batch_total: int = 0            # 批量生成总数
    batch_completed: int = 0        # 批量生成已完成数
    batch_results: Optional[List[Dict]] = None  # 批量生成结果列表
    gen_text: Optional[str] = None  # FireRedTTS3-Instruct 音色设计/语义编辑返回的 CoT 文本
    result_meta: Optional[Dict[str, Any]] = None  # 处理器返回的附加元数据（duration/truncated 等，供前端展示）

    def to_dict(self) -> Dict:
        """转换为字典"""
        return asdict(self)


class ModelState:
    """模型状态跟踪"""
    def __init__(self, model_name: str):
        self.model_name = model_name
        self.is_busy = False
        self.current_task_id: Optional[str] = None
        self.task_start_time: Optional[str] = None
        self.completed_count = 0
        self.failed_count = 0
        self.total_execution_time = 0.0  # 秒

    def start_task(self, task_id: str):
        """开始执行任务"""
        self.is_busy = True
        self.current_task_id = task_id
        self.task_start_time = datetime.now().isoformat()

    def end_task(self, success: bool = True, execution_time: float = 0.0):
        """结束任务"""
        self.is_busy = False
        self.current_task_id = None
        self.task_start_time = None
        if success:
            self.completed_count += 1
        else:
            self.failed_count += 1
        self.total_execution_time += execution_time

    def to_dict(self) -> Dict:
        """转换为字典"""
        return {
            "model_name": self.model_name,
            "is_busy": self.is_busy,
            "current_task_id": self.current_task_id,
            "task_start_time": self.task_start_time,
            "completed_count": self.completed_count,
            "failed_count": self.failed_count,
            "total_execution_time": round(self.total_execution_time, 2)
        }


class TaskQueue:
    """任务队列管理器 - 支持模型级并发控制"""

    # 模型并发配置：每个模型允许的最大并发数
    DEFAULT_MODEL_CONCURRENCY = {
        "voxcpm": 1,      # 本地GPU模型，串行执行
        "qwen3tts": 1,    # 本地GPU模型，串行执行
        "omnivoice": 2,   # 独立HTTP服务，可有限并行
        "cosyvoice": 2,   # 独立HTTP服务，可有限并行
        "fireredtts3": 2, # 独立HTTP服务，可有限并行
        "pilottts": 1,    # 本地GPU模型，串行执行
        "gptsovits": 1,   # 独立GPU服务，串行执行
        "dotstts": 1,     # 本地GPU模型，串行执行
        "fishspeech": 1,  # 单卡21GB显存、~4.5tok/s 重模型，_infer_lock 本就串行；
                          # 并发2会两条挤一卡互相拖慢(单条23-60s)并致 /health 3s
                          # 健康检查超时误报"服务未启动"，故降为1
        "indextts": 1,    # 本地GPU模型，串行执行
        "fireredtts": 1,  # 本地GPU模型，串行执行
        "chattts": 1,     # 本地GPU模型，串行执行
        "f5tts": 1,       # 本地GPU模型，串行执行
        "openvoice": 1,   # 本地GPU模型，串行执行
        "seedvc": 1,      # 独立GPU服务，推理线程锁串行（_infer_lock）；
                          # 音声转换单条即可跑数十秒（30扩散步），无需并发
        "meanvc": 1,      # 独立GPU服务，推理线程锁串行（_infer_lock）；
                          # MeanFlow 两步推理很快但 ASR/SV 特征提取占大头，串行即可
        "vevo": 1,        # 独立GPU服务，推理线程锁串行（_infer_lock）；
                          # FMT 反扩散 32 步（12s 源约 2.8s 推理），单条数十秒内，串行即可
        "sovits": 1,      # 独立GPU服务，推理线程锁串行（_infer_lock）；
                          # 切片逐段推理（段数×~0.5s），训练期间该槽拒绝推理
        "yue": 1,         # 独立GPU服务，推理线程锁串行（_infer_lock）；
                          # 整首歌生成单条 30-60s，串行即可
        "dasheng": 1,     # 独立GPU服务，推理线程锁串行（_infer_lock）；
                          # 场景音频生成单条 10-30s，串行即可
    }

    # GPU 组映射：同组模型共享同一张物理 GPU，组内总并发受限以防 OOM。
    # - "__local__"：主进程内加载的本地模型。它们都通过 CUDA_VISIBLE_DEVICES
    #   被钉在主进程所在的那张卡（start_server.sh 的 MAIN_GPU）。运行时由
    #   _get_model_gpu_group 解析为实际卡组 "gpu_{GPU_ID}"，组并发按该卡空闲
    #   显存动态核定（见 _compute_local_group_concurrency）。
    #   将来若主进程可见多卡、各引擎加载到不同 cuda:N，则不同引擎自动落入不同
    #   卡组并行；同卡仍共享组并发上限防 OOM。
    # - 各独立子服务独占一张卡（各自 *_GPU），互不影响，归入独立组（组并发=模型并发）。
    # 未列出的模型默认归入 "__local__"（保守串行）。
    MODEL_GPU_GROUP = {
        # 本地引擎归 "__slot__"：运行时按 gpu_allocator 的槽位解析为
        # gpu_{本地卡号} 组。不同槽位落到不同卡→不同组→跨卡并行；
        # 同卡（同槽位）多引擎共享组并发=1，串行防 OOM。
        "fireredtts": "__slot__", "chattts": "__slot__",
        "f5tts": "__slot__", "openvoice": "__slot__",
        # 独立子服务各占一张卡，各自独立组（组并发=模型并发）
        "voxcpm": "voxcpm", "qwen3tts": "qwen3tts",
        "dotstts": "dotstts", "indextts": "indextts",
        "omnivoice": "omnivoice", "cosyvoice": "cosyvoice",
        "pilottts": "pilottts", "gptsovits": "gptsovits",
        "fishspeech": "fishspeech",
        "seedvc": "seedvc",
        "meanvc": "meanvc",
        "vevo": "vevo",
        "sovits": "sovits",
        "yue": "yue",
        "dasheng": "dasheng",
        "acemusic": "acemusic",
    }
    # 各 GPU 组允许的最大并发数（可被环境变量 MAX_CONCURRENT_GROUP_<NAME> 覆盖）。
    # 子服务组与其模型并发一致；本地卡组（gpu_N）并发=1（同卡多引擎串行防 OOM）。
    DEFAULT_GROUP_CONCURRENCY = {
        "voxcpm": 2, "qwen3tts": 2, "dotstts": 1, "indextts": 1,
        "omnivoice": 2, "cosyvoice": 2, "pilottts": 1,
        "gptsovits": 1, "fishspeech": 1, "seedvc": 1, "meanvc": 1, "vevo": 1, "sovits": 1,
        "yue": 1,
        "dasheng": 1,
        "acemusic": 1,
    }

    def __init__(self, max_workers: int = 1, storage_dir: str = None):
        """
        初始化任务队列

        Args:
            max_workers: 最大并发工作线程数（TTS模型通常只能串行执行）
            storage_dir: 任务记录存储目录
        """
        self.max_workers = max_workers
        self.storage_dir = storage_dir or os.path.join(OUTPUTS_DIR, "task_records")
        os.makedirs(self.storage_dir, exist_ok=True)

        # 内存中的任务存储
        self.tasks: Dict[str, TaskRecord] = {}
        # 使用列表+锁实现真正的优先级队列（asyncio.Queue不支持优先级排序）
        self._pending_list: List[tuple] = []
        self._queue_event = asyncio.Event()
        self.processing_tasks: Dict[str, TaskRecord] = {}

        # 存储运行中的 asyncio.Task 句柄，用于取消执行中的任务
        self._active_tasks: Dict[str, asyncio.Task] = {}

        # 执行控制
        self._running = False
        self._worker_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._cleanup_task: Optional[asyncio.Task] = None

        # 任务处理器映射
        self._handlers: Dict[str, Callable] = {}

        # 模型状态跟踪
        self._model_states: Dict[str, ModelState] = {}
        self._model_concurrency: Dict[str, int] = {}
        # GPU 组并发跟踪（防止主进程单卡上多个本地模型同时跑导致 OOM）
        self._group_concurrency: Dict[str, int] = {}
        self._init_model_config()

        # 加载历史任务
        self._load_tasks()

        system_logger.info(f"【任务队列】初始化完成，存储目录: {self.storage_dir}")

    def _slot_group(self, slot: int) -> str:
        """槽位号 → GPU 组键。slot N 对应本地 cuda:N（由 CUDA_VISIBLE_DEVICES 重映射）。"""
        return f"gpu_{slot}"

    def _init_model_config(self):
        """初始化模型并发配置"""
        # 从环境变量读取配置，或使用默认值
        for model, default_concurrency in self.DEFAULT_MODEL_CONCURRENCY.items():
            env_key = f"MAX_CONCURRENT_{model.upper()}"
            concurrency = int(os.environ.get(env_key, default_concurrency))
            self._model_concurrency[model] = concurrency
            self._model_states[model] = ModelState(model)
            system_logger.info(f"【任务队列】模型 {model} 并发数: {concurrency}")
        # 子服务组：从默认值/环境变量读取
        for group, default_concurrency in self.DEFAULT_GROUP_CONCURRENCY.items():
            env_key = f"MAX_CONCURRENT_GROUP_{group.upper()}"
            self._group_concurrency[group] = int(os.environ.get(env_key, default_concurrency))
            system_logger.info(f"【任务队列】GPU组 {group} 并发上限: {self._group_concurrency[group]}")
        # 本地卡组：为每个出现的槽位卡初始化一个组，并发=1（同卡多引擎串行防 OOM）。
        # 不同槽位卡各自独立组 → 跨卡并行。
        try:
            from backend.core.gpu_allocator import get_engine_slot, get_all_physical_gpus
            # 遍历本地引擎，为它们的槽位建组
            local_models = [m for m, g in self.MODEL_GPU_GROUP.items() if g == "__slot__"]
            seen_slots = set()
            # 循环外缓存一次物理卡列表，避免每个本地引擎重复触发 _init() 与列表复制
            physical_gpus = get_all_physical_gpus()
            for m in local_models:
                slot = get_engine_slot(m)
                if slot in seen_slots:
                    continue
                seen_slots.add(slot)
                grp = self._slot_group(slot)
                # 本地卡组并发默认 1；可用 MAX_CONCURRENT_GROUP_GPU_{N} 覆盖
                env_key = f"MAX_CONCURRENT_GROUP_{grp.upper()}"
                self._group_concurrency[grp] = int(os.environ.get(env_key, 1))
                system_logger.info(
                    f"【任务队列】本地卡组 {grp} 并发上限: {self._group_concurrency[grp]} "
                    f"(物理卡: {physical_gpus[slot] if slot < len(physical_gpus) else '?'})"
                )
        except Exception as e:
            system_logger.warning(f"【任务队列】初始化本地卡组失败，本地引擎将回退到默认组: {e}")
            self._group_concurrency[self._slot_group(0)] = 1

    def _get_model_gpu_group(self, model: str) -> str:
        """
        获取模型所属 GPU 组。
        "__slot__" 本地引擎 → 按 gpu_allocator 槽位解析为 gpu_{本地卡号} 组；
        子服务 → 其独立组名；未列出默认归槽位 0 的卡组（保守串行）。
        """
        grp = self.MODEL_GPU_GROUP.get(model, "__slot__")
        if grp == "__slot__":
            try:
                from backend.core.gpu_allocator import get_engine_slot
                return self._slot_group(get_engine_slot(model))
            except Exception:
                return self._slot_group(0)
        return grp

    def _get_group_running_count(self, group: str) -> int:
        """获取指定 GPU 组当前运行中的任务数"""
        count = 0
        for task in self.processing_tasks.values():
            if self._get_model_gpu_group(task.model) == group:
                count += 1
        return count

    def get_model_state(self, model: str) -> Optional[ModelState]:
        """获取模型状态"""
        return self._model_states.get(model)

    def get_all_model_states(self) -> Dict[str, Dict]:
        """获取所有模型状态"""
        return {name: state.to_dict() for name, state in self._model_states.items()}

    def _get_model_running_count(self, model: str) -> int:
        """获取指定模型正在运行的任务数"""
        count = 0
        for task in self.processing_tasks.values():
            if task.model == model:
                count += 1
        return count
    
    def _get_pending_count(self) -> int:
        """获取等待中的任务数量"""
        return len(self._pending_list)

    @property
    def pending_count(self) -> int:
        """等待任务数（公开只读；lifespan 据此决定重启后是否启动 worker，
        不直接访问私有 _pending_list——评审 2567602 #280）"""
        return len(self._pending_list)
    
    def _pop_next_task(self) -> Optional[TaskRecord]:
        """弹出优先级最高的任务"""
        if not self._pending_list:
            return None
        # 按优先级排序（数字越小优先级越高），相同优先级按创建时间先后
        self._pending_list.sort(key=lambda x: (x[0], x[1]))
        _, _, task = self._pending_list.pop(0)
        return task
    
    def _add_pending_task(self, priority: int, created_at: str, task: TaskRecord):
        """添加任务到等待列表"""
        self._pending_list.append((priority, created_at, task))
        # 重新排序确保优先级正确
        self._pending_list.sort(key=lambda x: (x[0], x[1]))
    
    def _load_tasks(self):
        """从磁盘加载历史任务（纯加载，不修改任何任务状态）。

        注意：本方法在 TaskQueue 构造时（即 backend.task_queue 模块 import 时）执行，
        此时 uvicorn 尚未 bind 端口。任何一次失败的启动（如端口被占导致 bind 失败、
        或被人裸拉第二个进程）都会走到这里。若在此处就把 processing 任务改成 failed，
        会误杀仍在第一个进程里运行的任务。故此处只读不写，状态恢复延迟到
        recover_interrupted_tasks()，由 lifespan startup（bind 成功后）显式调用。
        """
        try:
            for filename in os.listdir(self.storage_dir):
                if filename.endswith('.json'):
                    filepath = os.path.join(self.storage_dir, filename)
                    try:
                        with open(filepath, 'r', encoding='utf-8') as f:
                            data = json.load(f)
                            task = TaskRecord(**data)
                            self.tasks[task.task_id] = task
                    except Exception as e:
                        system_logger.warning(f"【任务队列】加载任务失败 {filename}: {e}")

            system_logger.info(f"【任务队列】加载了 {len(self.tasks)} 个历史任务")
        except Exception as e:
            system_logger.error(f"【任务队列】加载任务出错: {e}")

    def recover_interrupted_tasks(self):
        """恢复上一轮运行中被中断的任务（processing → failed）。

        必须且只能在应用真正启动成功（bind 端口、获得单实例锁）之后调用——
        即 lifespan startup 里。这样失败的启动进程不会跑到这里，也就不会误杀
        仍在其他进程中运行的任务。
        """
        try:
            recovered = 0
            for task in list(self.tasks.values()):
                if task.status == TaskStatus.PROCESSING.value:
                    # 上一轮运行中被中断（服务重启/崩溃）的任务仍停在 processing，
                    # 但其执行协程已不存在，不会被任何 worker 继续处理，会永久卡住。
                    # 此时本进程已是唯一合法实例，可安全标记为 failed，使其可删除/重试。
                    task.status = TaskStatus.FAILED.value
                    task.error_message = "任务执行被中断（服务重启），已自动标记为失败，可重试"
                    task.completed_at = datetime.now().isoformat()
                    self._save_task(task)
                    recovered += 1
                    system_logger.warning(
                        f"【任务队列】恢复中断任务: {task.task_id} processing->failed "
                        f"(batch {task.batch_completed}/{task.batch_total})"
                    )
            if recovered:
                system_logger.info(f"【任务队列】恢复 {recovered} 个中断任务")

            # queued 任务在进程重启后会丢失内存队列位置（_pending_list 不持久化），
            # 此处重新入队使其继续被调度；保持原有提交优先级与提交顺序。
            requeued = 0
            for task in sorted(self.tasks.values(), key=lambda t: t.task_id):
                if task.status == TaskStatus.QUEUED.value:
                    self._add_pending_task(task.priority, task.created_at, task)
                    requeued += 1
                    system_logger.info(
                        f"【任务队列】重启后重新入队: {task.task_id} [模型={task.model}]")
            if requeued:
                system_logger.info(f"【任务队列】重新入队 {requeued} 个排队中任务")
        except Exception as e:
            system_logger.error(f"【任务队列】恢复中断任务出错: {e}")
    
    def _save_task(self, task: TaskRecord):
        """保存任务到磁盘（原子写入：先写临时文件，再 rename）"""
        try:
            filepath = os.path.join(self.storage_dir, f"{task.task_id}.json")
            tmp_path = filepath + ".tmp"
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(task.to_dict(), f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, filepath)  # 原子重命名，避免进程崩溃导致文件损坏
        except Exception as e:
            system_logger.error(f"【任务队列】保存任务失败 {task.task_id}: {e}")
    
    def register_handler(self, model: str, handler: Callable):
        """
        注册任务处理器
        
        Args:
            model: 模型名称
            handler: 处理函数，接收 TaskRecord 参数，返回音频文件路径
        """
        self._handlers[model] = handler
        # 自动注册模型状态和并发配置
        if model not in self._model_states:
            self._model_states[model] = ModelState(model)
        if model not in self._model_concurrency:
            default = self.DEFAULT_MODEL_CONCURRENCY.get(model, 1)
            env_key = f"MAX_CONCURRENT_{model.upper()}"
            concurrency = int(os.environ.get(env_key, default))
            self._model_concurrency[model] = concurrency
        system_logger.info(f"【任务队列】注册处理器: {model}")
    
    async def submit_task(
        self,
        user_id: str,
        model: str,
        mode: str,
        text: str,
        params: Dict[str, Any] = None,
        priority: int = 0
    ) -> TaskRecord:
        """
        提交任务到队列
        
        Args:
            user_id: 用户标识
            model: TTS模型名称
            mode: 生成模式
            text: 合成文本
            params: 其他参数
            priority: 优先级（数字越小优先级越高，默认0）
            
        Returns:
            TaskRecord: 任务记录
        """
        task_id = f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        
        task = TaskRecord(
            task_id=task_id,
            user_id=user_id,
            model=model,
            mode=mode,
            text=text,
            params=params or {},
            status=TaskStatus.QUEUED.value,
            priority=priority
        )
        
        async with self._lock:
            self.tasks[task_id] = task
            self._save_task(task)
        
        # 添加到优先级队列
        self._add_pending_task(priority, task.created_at, task)
        self._queue_event.set()
        
        system_logger.info(f"【任务队列】任务已提交: {task_id} | 用户: {user_id} | 模型: {model} | 优先级: {priority}")

        # 广播 submitted 事件（SSE 实时通知前端新任务入队）
        task_event_bus.publish({
            "event": "submitted",
            "task_id": task_id,
            "data": {"model": model, "mode": mode, "status": task.status}
        })

        # 确保工作线程在运行
        if not self._running:
            await self.start()

        return task
    
    async def start(self):
        """启动任务队列处理器"""
        if self._running:
            return

        self._running = True
        # 设置进度更新器的事件循环
        try:
            loop = asyncio.get_running_loop()
            progress_updater.set_loop(loop)
            # 同步设置事件总线的事件循环（SSE 实时通知用）
            task_event_bus.set_loop(loop)
        except RuntimeError:
            pass

        self._worker_task = asyncio.create_task(self._worker_loop())
        # 启动定时清理
        await self.start_cleanup_scheduler(interval_hours=24)
        system_logger.info("【任务队列】处理器已启动")
    
    async def stop(self):
        """停止任务队列处理器"""
        self._running = False
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
        system_logger.info("【任务队列】处理器已停止")
    
    def update_task_progress(self, task_id: str, progress: int):
        """
        更新任务进度
        
        Args:
            task_id: 任务ID
            progress: 进度百分比 (0-100)
        """
        task = self.tasks.get(task_id)
        if task and task.status == TaskStatus.PROCESSING.value:
            task.progress = max(0, min(100, progress))
            # 进度更新不频繁写入磁盘，仅在关键节点保存
            if progress in [25, 50, 75, 100]:
                self._save_task(task)

    def update_batch_progress(self, task_id: str, completed: int, total: int):
        """
        更新批量生成进度

        Args:
            task_id: 任务ID
            completed: 已完成数量
            total: 总数量
        """
        task = self.tasks.get(task_id)
        if task and task.status == TaskStatus.PROCESSING.value:
            task.batch_completed = completed
            task.batch_total = total
            if total > 0:
                task.progress = int((completed / total) * 100)
            system_logger.info(f"【进度更新】{task_id}: {completed}/{total} = {task.progress}%")
            # 每完成5个或全部完成时保存
            if completed % 5 == 0 or completed == total:
                self._save_task(task)
            # 广播 progress 事件（SSE 实时更新批量进度条）
            task_event_bus.publish({
                "event": "progress",
                "task_id": task_id,
                "data": {"completed": completed, "total": total, "progress": task.progress}
            })
        else:
            system_logger.warning(f"【进度更新】跳过 {task_id}: task={'存在' if task else '不存在'} status={task.status if task else 'N/A'}")

    async def _worker_loop(self):
        """工作线程主循环 - 支持模型级并发"""
        system_logger.info("【任务队列】工作线程已启动（模型级并发模式）")
        while self._running:
            try:
                # 等待有任务或事件
                if not self._pending_list:
                    self._queue_event.clear()
                    try:
                        await asyncio.wait_for(self._queue_event.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue

                # 获取当前各模型运行中的任务数
                running_models = {}
                # 同时统计各 GPU 组运行中的任务数（防止主进程单卡多模型并发 OOM）
                running_groups = {}
                for tid, t in list(self.processing_tasks.items()):
                    running_models[t.model] = running_models.get(t.model, 0) + 1
                    grp = self._get_model_gpu_group(t.model)
                    running_groups[grp] = running_groups.get(grp, 0) + 1

                # 调试日志
                if self._pending_list:
                    pending_models = [t.model for (_, _, t) in self._pending_list]
                    system_logger.info(f"【任务队列】调试: running_models={running_models}, running_groups={running_groups}, pending={pending_models}")

                # 一次性收集所有可执行的任务（检查模型级与 GPU 组级并发限制）
                tasks_to_dispatch = []
                async with self._lock:
                    # 遍历 pending_list 找到所有可执行的任务
                    remaining = []
                    # 跟踪每个模型在本次派发中已分配的任务数
                    model_dispatch_count = {}
                    # 跟踪每个 GPU 组在本次派发中已分配的任务数
                    group_dispatch_count = {}

                    while self._pending_list:
                        item = heapq.heappop(self._pending_list)
                        _, _, candidate = item
                        model = candidate.model

                        # 获取该模型的并发限制
                        max_concurrent = self._model_concurrency.get(model, 1)
                        currently_running = running_models.get(model, 0)
                        already_dispatched = model_dispatch_count.get(model, 0)

                        # 获取该模型所属 GPU 组的并发限制
                        grp = self._get_model_gpu_group(model)
                        max_group_concurrent = self._group_concurrency.get(grp, 1)
                        group_running = running_groups.get(grp, 0)
                        group_dispatched = group_dispatch_count.get(grp, 0)

                        # 同时满足模型级与 GPU 组级并发限制才可派发
                        model_ok = currently_running + already_dispatched < max_concurrent
                        group_ok = group_running + group_dispatched < max_group_concurrent
                        if model_ok and group_ok:
                            tasks_to_dispatch.append(candidate)
                            model_dispatch_count[model] = already_dispatched + 1
                            group_dispatch_count[grp] = group_dispatched + 1
                            system_logger.info(f"【任务队列】调试: 选中任务 {candidate.task_id} [模型={model}, 模型并发={currently_running + already_dispatched + 1}/{max_concurrent}, GPU组={grp} {group_running + group_dispatched + 1}/{max_group_concurrent}]")
                        else:
                            remaining.append(item)
                            reason = []
                            if not model_ok:
                                reason.append(f"模型并发限制({max_concurrent})")
                            if not group_ok:
                                reason.append(f"GPU组{grp}并发限制({max_group_concurrent})")
                            system_logger.info(f"【任务队列】调试: 跳过任务 {candidate.task_id} [模型={model}] - {'/'.join(reason)}")

                    # 把剩下的放回去
                    for item in remaining:
                        heapq.heappush(self._pending_list, item)

                if not tasks_to_dispatch:
                    # 所有任务都被同模型任务阻塞，等待一下
                    system_logger.info(f"【任务队列】所有模型繁忙中，等待空闲: {list(running_models.keys())}")
                    await asyncio.sleep(0.3)
                    continue

                # 批量派发所有可并行执行的任务
                # 过滤掉已取消的任务（必须在锁内读取，防止与 cancel_task 产生 TOCTOU 竞态）
                valid_tasks = []
                async with self._lock:
                    for task in tasks_to_dispatch:
                        current = self.tasks.get(task.task_id)
                        if current and current.status == TaskStatus.CANCELLED.value:
                            system_logger.info(f"【任务队列】跳过已取消任务: {task.task_id}")
                            continue
                        valid_tasks.append(task)

                    # 将有效任务标记为执行中，防止同模型任务被重复派发
                    for task in valid_tasks:
                        task.status = TaskStatus.PROCESSING.value
                        task.started_at = datetime.now().isoformat()
                        self.processing_tasks[task.task_id] = task

                # 持久化在锁外执行（避免IO阻塞锁）
                for task in valid_tasks:
                    self._save_task(task)

                    # 更新模型状态
                    model_state = self._model_states.get(task.model)
                    if model_state:
                        model_state.start_task(task.task_id)

                for task in valid_tasks:
                    system_logger.info(f"【任务队列】派发任务: {task.task_id} [模型={task.model}]")
                    # 使用 asyncio.create_task 让不同模型的任务可以并行执行
                    async_task = asyncio.create_task(self._execute_task(task))
                    # 存储 asyncio.Task 句柄，用于取消运行中的任务
                    async with self._lock:
                        self._active_tasks[task.task_id] = async_task

            except Exception as e:
                system_logger.error(f"【任务队列】工作线程错误: {e}")
                import traceback
                traceback.print_exc()
                await asyncio.sleep(1)

    async def _execute_task(self, task: TaskRecord):
        """执行单个任务"""
        import time
        start_time = time.time()

        # 检查任务是否已被取消（在dispatch和execute之间可能被取消）
        current = self.tasks.get(task.task_id)
        if current and current.status == TaskStatus.CANCELLED.value:
            system_logger.info(f"【任务队列】任务已被取消，跳过执行: {task.task_id}")
            async with self._lock:
                self.processing_tasks.pop(task.task_id, None)
                # 评审复检阻断项 3：早退路径同样要清理 _active_tasks（731 行无条件写入）
                self._active_tasks.pop(task.task_id, None)
            self._save_task(task)
            # 广播终态事件（与 finally 同语义，前端 SSE 才能感知 cancelled）
            task_event_bus.publish({
                "event": TaskStatus.CANCELLED.value,
                "task_id": task.task_id,
                "data": {"model": task.model, "mode": task.mode,
                         "status": TaskStatus.CANCELLED.value},
            })
            # 恢复模型状态
            model_state = self._model_states.get(task.model)
            if model_state:
                model_state.end_task(success=False)
            return

        handler = self._handlers.get(task.model)
        if not handler:
            task.status = TaskStatus.FAILED.value
            task.error_message = f"未找到模型 {task.model} 的处理器"
            task.completed_at = datetime.now().isoformat()
            async with self._lock:
                self.processing_tasks.pop(task.task_id, None)
                # 评审复检阻断项 3：同上，清理 asyncio.Task 句柄
                self._active_tasks.pop(task.task_id, None)
            self._save_task(task)
            # 广播终态事件（failed），前端 SSE 才能感知而非只能轮询发现
            task_event_bus.publish({
                "event": task.status,
                "task_id": task.task_id,
                "data": {"model": task.model, "mode": task.mode,
                         "status": task.status,
                         "error_message": task.error_message},
            })
            # 更新模型状态
            model_state = self._model_states.get(task.model)
            if model_state:
                model_state.end_task(success=False)
            system_logger.error(f"【任务队列】任务执行失败 {task.task_id}: {task.error_message}")
            return

        # 更新状态为执行中
        task.status = TaskStatus.PROCESSING.value
        task.started_at = datetime.now().isoformat()
        task.progress = 0
        async with self._lock:
            self.processing_tasks[task.task_id] = task
        self._save_task(task)
        # 广播 processing 事件
        task_event_bus.publish({
            "event": "processing",
            "task_id": task.task_id,
            "data": {"model": task.model, "mode": task.mode, "started_at": task.started_at}
        })

        system_logger.info(f"【任务队列】开始执行任务: {task.task_id} [模型={task.model}, 模式={task.mode}]")

        # 记录当前并发执行的任务数
        running_count = len(self.processing_tasks)
        running_models = set()
        for tid, t in list(self.processing_tasks.items()):
            running_models.add(t.model)
        if running_count > 1:
            system_logger.info(f"【任务队列】当前并发任务数: {running_count}, 运行的模型: {running_models}")

        success = False
        # 动态计算超时：进程内推理模型（含模型加载、串行批量）按 batch_count 放大；
        # 子服务模型维持固定 180s 上限。
        timeout = self._compute_task_timeout(task)
        try:
            # 执行处理函数，超时防止单个任务永久阻塞队列（批量任务按条数放大）
            result = await asyncio.wait_for(handler(task), timeout=timeout)

            # 更新成功状态
            task.status = TaskStatus.COMPLETED.value
            task.audio_file = result.get('audio_file')
            task.audio_url = result.get('audio_url')
            task.batch_results = result.get('batch_results')
            task.gen_text = result.get('gen_text')
            # 附加元数据（duration/truncated/sample_rate 等）——处理器可返回任意展示字段
            meta = {k: v for k, v in result.items()
                    if k not in ('audio_file', 'audio_url', 'batch_results', 'gen_text')}
            if meta:
                task.result_meta = meta
            task.progress = 100
            task.completed_at = datetime.now().isoformat()
            success = True

            system_logger.info(f"【任务队列】任务完成: {task.task_id} | 文件: {task.audio_file}")

        except asyncio.TimeoutError:
            # 注意：asyncio.wait_for 触发的任务级超时，elapsed 必然接近 timeout。
            # 但下游子服务（aiohttp 健康检查 / HTTP 调用）的 TimeoutError 也会冒泡到这里，
            # 若直接套用"任务执行超时（{timeout}秒）"文案会严重误导——实际只跑了几秒。
            # 故先校验已执行时长：远小于 timeout 说明是下游超时，转走通用失败分支透出真实原因。
            batch_count = (task.params or {}).get('batch_count', 1)
            elapsed = time.time() - start_time
            batch_total = getattr(task, 'batch_total', 0) or 0
            batch_completed = getattr(task, 'batch_completed', 0) or 0

            if elapsed < timeout * 0.5:
                # 非任务级超时：下游子服务抛出的 TimeoutError，按普通失败处理
                task.status = TaskStatus.FAILED.value
                task.error_message = (
                    f"下游服务响应超时（已执行 {elapsed:.1f}s，未达任务超时 {timeout}s）。"
                    f"可能是子服务未启动或无响应，请检查对应 TTS 服务状态。"
                )
                task.completed_at = datetime.now().isoformat()
                system_logger.error(
                    f"【任务队列】下游超时（非任务级） {task.task_id} | 模型={task.model} 模式={task.mode} "
                    f"超时阈值={timeout}s 实际执行={elapsed:.1f}s "
                    f"进度={batch_completed}/{batch_total} started_at={task.started_at}"
                )
            else:
                task.status = TaskStatus.FAILED.value
                # 文案带上实际已执行时长，避免在边界情形（下游接近预算 50% 后才超时）
                # 下被误读为「真正跑满 timeout」——启发式判断无法 100% 区分两类超时，
                # 至少让展示出的失败原因反映真实耗时，便于排查真实下游故障。
                task.error_message = (
                    f"任务执行超时（阈值 {timeout}s，已执行 {elapsed:.1f}s）。"
                    f"若耗时远小于阈值，可能是下游子服务无响应，请检查对应 TTS 服务状态。"
                )
                task.completed_at = datetime.now().isoformat()
                # 超时诊断：打印已执行时长、进度、启动时间，定位时间黑洞
                system_logger.error(
                    f"【任务队列】任务超时 {task.task_id} | 模型={task.model} 模式={task.mode} "
                    f"批量={batch_count} 超时={timeout}s 已执行={elapsed:.1f}s "
                    f"进度={batch_completed}/{batch_total} started_at={task.started_at}"
                )
        except asyncio.CancelledError:
            task.status = TaskStatus.CANCELLED.value
            task.error_message = "任务已被取消"
            task.completed_at = datetime.now().isoformat()
            elapsed = time.time() - start_time
            system_logger.info(
                f"【任务队列】任务被取消 {task.task_id} | 已执行={elapsed:.1f}s"
            )
        except Exception as e:
            task.status = TaskStatus.FAILED.value
            # 识别音频内容校验失败：写入 error_code 供前端区分可重试失败，
            # 并用面向用户的 user_message 替代技术异常文本。
            error_code = getattr(e, "error_code", None)
            if error_code == "AUDIO_VERIFY_FAILED":
                task.error_code = error_code
                task.error_message = getattr(e, "user_message", str(e))
            else:
                task.error_message = str(e)
            task.completed_at = datetime.now().isoformat()
            elapsed = time.time() - start_time
            batch_total = getattr(task, 'batch_total', 0) or 0
            batch_completed = getattr(task, 'batch_completed', 0) or 0
            # 失败诊断：异常类型 + 堆栈 + 已执行时长 + 进度
            import traceback
            system_logger.error(
                f"【任务队列】任务失败 {task.task_id} | 模型={task.model} 模式={task.mode} "
                f"异常={type(e).__name__}: {e} 已执行={elapsed:.1f}s "
                f"进度={batch_completed}/{batch_total}"
            )
            system_logger.error(f"【任务队列】失败堆栈:\n{traceback.format_exc()}")

        finally:
            execution_time = time.time() - start_time
            async with self._lock:
                if task.task_id in self.processing_tasks:
                    del self.processing_tasks[task.task_id]
                # 清理 asyncio.Task 句柄
                self._active_tasks.pop(task.task_id, None)
            self._save_task(task)
            # 广播终态事件（completed/failed/cancelled），前端据 SSE 局部刷新
            task_event_bus.publish({
                "event": task.status,  # completed | failed | cancelled
                "task_id": task.task_id,
                "data": {
                    "model": task.model,
                    "mode": task.mode,
                    "status": task.status,
                    "audio_url": task.audio_url,
                    "error_message": task.error_message,
                    "error_code": task.error_code,
                    "progress": task.progress,
                    "batch_total": task.batch_total,
                    "batch_completed": task.batch_completed,
                    "batch_results": task.batch_results,
                    "completed_at": task.completed_at,
                    "execution_time": round(execution_time, 2),
                    "gen_text": task.gen_text,
                }
            })
            # 更新模型状态
            model_state = self._model_states.get(task.model)
            if model_state:
                model_state.end_task(success=success, execution_time=execution_time)
            # 任务执行完后清理显存
            try:
                import torch
                import gc
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                    torch.cuda.synchronize()
            except Exception as e:
                system_logger.warning(f"【任务队列】显存清理出错: {e}")
    
    # 批量任务超时配置：所有模型均按 batch_count 动态放大。
    # 公式: timeout = BASE + batch_count * PER_UNIT[model]
    # - BASE: 基础预算，覆盖模型冷启动加载 / 子服务唤醒 / 单条固定开销
    # - PER_UNIT: 每条批量生成的预算，按模型批量并发度折算
    #   * 进程内串行（qwen3tts/voxcpm）与子服务串行（pilottts/gptsovits）并发=1，按 30s/条
    #   * 子服务并发（omnivoice/cosyvoice）并发=2，按 15s/条（30s ÷ 并发度）
    # 单条任务（batch_count=1）退化为 BASE + 单条预算，足够覆盖推理本身。
    _TASK_TIMEOUT_BASE = 120
    _TASK_TIMEOUT_PER_UNIT = {
        "qwen3tts": 30,   # 进程内串行
        "voxcpm": 30,     # 进程内串行
        "pilottts": 30,   # 子服务串行（GPU，信号量并发=1）
        "gptsovits": 30,  # 子服务串行（GPU，信号量并发=1）
        "omnivoice": 15,  # 子服务并发=2 → 30/2
        "cosyvoice": 15,  # 子服务并发=2 → 30/2
        "fireredtts3": 30, # 含懒加载首响应(~10-20s)+推理，按30s/条留余量
        # Fish-Speech Dual-AR 单条推理约 42-46s（4.5 tok/s，44.1kHz 高保真），
        # 远高于其它模型 30s/条预算，按 60s/条留余量，避免批量任务被误判超时。
        "fishspeech": 60,
        # Seed-VC 音声转换：单条推理 RTF 随源音频时长变化（12s 源约 8s 推理），
        # 加上懒加载首响应 ~15s，按 30s/条留余量
        "seedvc": 30,
        # MeanVC 音声转换：MeanFlow 推理很快（12s 源约 1s），但 ASR 流式特征
        # 提取与懒加载首响应 ~20s 占大头，按 30s/条留余量
        "meanvc": 30,
        # Vevo 音声转换：FMT 反扩散 RTF≈0.23（12s 源约 2.8s），懒加载首响应
        # ~15s，按 30s/条留余量
        "vevo": 30,
        # so-vits-svc 歌声转换：切片逐段推理（段数×~0.5s），懒加载首响应
        # ~20s（contentvec+主模型），按 30s/条留余量
        "sovits": 30,
        # YuE2 歌曲生成：整首歌 AR+NAR 一体化生成（~46-70s 歌曲单条 20-40s），
        # 懒加载首响应 ~15s，按 90s/条留余量
        "yue": 90,
        # Dasheng-AudioGen 场景音频：DiT 去噪 25 步生成秒级音频（单条 10-30s），
        # 懒加载首响应 ~60s（8.7GB 权重），按 60s/条留余量
        "dasheng": 60,
        # Faster CosyVoice：vLLM 生成极快（RTFx 8+，单条秒级），但冷启动
        # 全量加载 ~150s（vLLM + token2wav），首条按 240s 留余量，
        # 后续条走常驻；批量条数多时冷启动费被均摊
        "fcosyvoice": 240,
        # Breeze TTS 2：qwen 系推理较慢，单条 20-60s，按 60s/条留余量
        "breeze": 60,
        # Drama3：fish 系对白生成，单条 10-30s，按 45s/条留余量
        "drama3": 45,
        # Ming-3.0-TTS：单条 10-25s（懒加载首响应 ~20s），按 45s/条留余量
        "mingtts": 45,
        # ACE-Music 歌曲生成：ABC 乐谱阶段是瓶颈（~5 tok/s），45s 歌全流程
        # ~110s、75s 歌 ~240s、300s 歌 ~15min（近似线性），叠加懒加载冷启动
        # ~6 分钟。评审 2567603 #979 高危：handler 内层 ClientTimeout =
        # duration*4+900，duration 上限 600 → 内层最长 3300s；外层预算
        # BASE + batch_count × per_unit 必须始终大于内层（见 _audiocpp_per_unit
        # 的同一约束），2700 会让 duration>480s 的长歌被外层误杀。
        # 3300 - 120 = 3180 恰好相等仍会同时触发，取 3240 留 60s 余量。
        "acemusic": 3240,
    }

    @classmethod
    def _audiocpp_per_unit(cls, model: str) -> Optional[int]:
        """audio.cpp 引擎族的超时查表。

        28 个 speech 引擎共用 8390 单服务，批量串行逐条转发（每条独立
        ClientTimeout=1200s 覆盖懒加载冷启动）；VC/音乐/音效 8 个引擎走
        /v1/tasks/run，单条即可能数分钟（音乐生成实测 2-5 分钟）。
        约束：外层预算 BASE + batch_count × per_unit 必须始终大于内层
        ClientTimeout(1200s)，否则内层永远等不到、任务被外层误杀
        （P1-9 修复初版的 120s/条就被单测抓住过：batch=1 只有 240s）。
        """
        from backend.task_handlers import AUDIOCPP_MODEL_MAP, AUDIOCPP_TASK_MODEL_MAP
        if model in AUDIOCPP_MODEL_MAP:
            # 单条 120 + 1080 = 1200s 恰好等于内层上限，批量按条线性放大
            return 1080
        if model in AUDIOCPP_TASK_MODEL_MAP:
            # 音乐/音效生成动辄 2-5 分钟且含大模型懒加载，预算须覆盖满内层 1200s
            return 1080
        return None
    _TASK_TIMEOUT_DEFAULT_PER_UNIT = 30  # 未知模型的兜底

    def _compute_task_timeout(self, task: TaskRecord) -> float:
        """根据模型与批量条数计算任务超时（秒）。

        所有模型统一公式 base + batch_count * per_unit，per_unit 按该模型
        批量并发度折算（并发越高单条均摊越少）。固定超时会在批量较大时
        误判失败，导致已生成的结果整批作废。
        """
        batch_count = int((task.params or {}).get('batch_count', 1) or 1)
        if batch_count < 1:
            batch_count = 1
        per_unit = self._TASK_TIMEOUT_PER_UNIT.get(task.model)
        if per_unit is None:
            per_unit = self._audiocpp_per_unit(task.model)
        if per_unit is None:
            per_unit = self._TASK_TIMEOUT_DEFAULT_PER_UNIT
        return float(self._TASK_TIMEOUT_BASE + batch_count * per_unit)

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        """获取任务记录"""
        return self.tasks.get(task_id)
    
    def get_user_tasks(
        self,
        user_id: str,
        status: Optional[str] = None,
        limit: int = 50
    ) -> List[TaskRecord]:
        """
        获取用户的任务列表
        
        Args:
            user_id: 用户标识
            status: 状态筛选（可选）
            limit: 返回数量限制
            
        Returns:
            List[TaskRecord]: 任务记录列表
        """
        user_tasks = [
            task for task in self.tasks.values()
            if task.user_id == user_id
        ]
        
        if status:
            user_tasks = [t for t in user_tasks if t.status == status]
        
        # 按创建时间倒序排列
        user_tasks.sort(key=lambda x: x.created_at, reverse=True)

        return user_tasks[:limit]

    def get_all_tasks(
        self,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        model: Optional[str] = None,
        user_id: Optional[str] = None
    ) -> List[TaskRecord]:
        """
        获取所有用户的任务列表（多用户共享视图）。

        用于任务列表页展示全局任务看板：所有用户都能看到彼此
        执行中/等待中/已完成的任务。取消/删除等操作仍由调用方
        按 user_id 校验权限（仅本人可操作自己的任务）。

        Args:
            status: 状态筛选（可选）
            limit: 返回数量限制
            offset: 偏移量（分页，从第 offset 条开始取 limit 条）
            model: 算法/模型筛选（可选）
            user_id: 仅返回该用户的任务（"我的任务"筛选，可选）
        """
        all_tasks = list(self.tasks.values())

        if user_id:
            all_tasks = [t for t in all_tasks if t.user_id == user_id]
        if status:
            all_tasks = [t for t in all_tasks if t.status == status]
        if model:
            all_tasks = [t for t in all_tasks if t.model == model]

        # 按创建时间倒序排列
        all_tasks.sort(key=lambda x: x.created_at, reverse=True)

        return all_tasks[offset:offset + limit]

    def count_all_tasks(self, status: Optional[str] = None, model: Optional[str] = None, user_id: Optional[str] = None) -> int:
        """返回符合筛选条件的任务总数（分页前），供前端翻页计算。"""
        tasks = self.tasks.values()
        if user_id:
            tasks = [t for t in tasks if t.user_id == user_id]
        if model:
            tasks = [t for t in tasks if t.model == model]
        if not status:
            return len(list(tasks)) if (model or user_id) else len(self.tasks)
        return sum(1 for t in tasks if t.status == status)

    def status_counts_all(self, model: Optional[str] = None, user_id: Optional[str] = None) -> Dict[str, int]:
        """返回各状态的全量任务计数（忽略分页与状态筛选，仅受 model/user_id 筛选影响）。
        供任务页统计栏显示稳定的各状态总数。"""
        counts = {"queued": 0, "processing": 0, "completed": 0, "failed": 0, "cancelled": 0, "retried": 0}
        for t in self.tasks.values():
            if model and t.model != model:
                continue
            if user_id and t.user_id != user_id:
                continue
            if t.status in counts:
                counts[t.status] += 1
        return counts

    def get_queue_status(self) -> Dict:
        """获取队列状态"""
        # 统计各模型排队中/等待中的任务数（不包含已完成/失败/取消）
        model_counts = {}
        for task in self.tasks.values():
            if task.status in (TaskStatus.PENDING.value, TaskStatus.QUEUED.value):
                model_counts[task.model] = model_counts.get(task.model, 0) + 1

        # 统计正在处理中的模型
        processing_models = {}
        for task in self.processing_tasks.values():
            processing_models[task.model] = processing_models.get(task.model, 0) + 1

        # 获取模型状态
        model_states = self.get_all_model_states()

        return {
            "pending_count": self._get_pending_count(),
            "processing_count": len(self.processing_tasks),
            "total_tasks": len(self.tasks),
            "is_running": self._running,
            "max_workers": self.max_workers,
            "model_counts": model_counts,
            "processing_models": processing_models,
            "concurrent_models": list(processing_models.keys()),
            "model_states": model_states,
            "model_concurrency": self._model_concurrency
        }
    
    async def cancel_task(self, task_id: str, user_id: str, is_admin: bool = False) -> bool:
        """
        取消任务

        Args:
            task_id: 任务ID
            user_id: 用户ID（用于权限验证）
            is_admin: 管理员可取消任意用户的任务

        Returns:
            bool: 是否成功取消
        """
        task = self.tasks.get(task_id)
        if not task or (not is_admin and task.user_id != user_id):
            return False
        
        if task.status in [TaskStatus.COMPLETED.value, TaskStatus.FAILED.value, TaskStatus.CANCELLED.value]:
            return False

        # 如果任务正在执行，发送 CancelledError 到对应的 asyncio.Task
        if task.status == TaskStatus.PROCESSING.value:
            async with self._lock:
                async_task = self._active_tasks.get(task_id)
            if async_task and not async_task.done():
                async_task.cancel()
                system_logger.info(f"【任务队列】已发送取消信号到运行中任务: {task_id}")
                return True
            return False
        
        # 从等待列表中移除
        async with self._lock:
            self._pending_list = [
                (p, c, t) for p, c, t in self._pending_list
                if t.task_id != task_id
            ]
        
        task.status = TaskStatus.CANCELLED.value
        task.completed_at = datetime.now().isoformat()
        self._save_task(task)

        system_logger.info(f"【任务队列】任务已取消: {task_id}")
        # 广播 cancelled 事件（队列中取消的分支；运行中取消由 _execute_task finally 广播）
        task_event_bus.publish({
            "event": "cancelled",
            "task_id": task_id,
            "data": {"status": task.status, "completed_at": task.completed_at}
        })
        return True
    
    def _delete_task_files(self, task: "TaskRecord"):
        """删除任务关联的磁盘文件：任务记录 json + 音频文件（含批量结果的各段音频与 zip 包）。

        供 delete_task（手动删单条）与 cleanup_old_tasks（手动批量清理接口）
        共用，保证「删任务记录必连带删音频」的联动一致性，避免出现
        「记录没了、音频留着」或「记录留着、音频没了」的撕裂。
        """
        task_id = task.task_id

        # 1. 删除任务记录 json
        filepath = os.path.join(self.storage_dir, f"{task_id}.json")
        if os.path.exists(filepath):
            try:
                os.remove(filepath)
            except Exception as e:
                system_logger.warning(f"【任务队列】删除任务记录失败 {filepath}: {e}")

        # 2. 收集要删除的音频文件（统一解析为磁盘绝对路径）
        files_to_delete = []
        if task.audio_file:
            files_to_delete.append(task.audio_file)
        # 批量任务：级联删除 batch_results 中的各段原始音频。
        # batch_results 条目字段名因生成版本而异：
        #   - 现行格式: {"url": "/audio/xxx.wav", "filename": "xxx.wav"}
        #   - 旧格式/单条: {"audio_file": "<绝对路径>", "audio_url": "/audio/xxx.wav"}
        # url / audio_url 是相对 URL（/audio/<filename>），需映射回 OUTPUTS_DIR 才能删除磁盘文件。
        if getattr(task, 'batch_results', None):
            for item in task.batch_results:
                if not isinstance(item, dict):
                    continue
                disk = item.get('audio_file')  # 绝对路径（优先）
                if disk:
                    files_to_delete.append(disk)
                    continue
                # 退而用文件名拼绝对路径：优先 filename，否则从 url/audio_url 中取末段
                fname = item.get('filename')
                if not fname:
                    url = item.get('url') or item.get('audio_url')
                    if url:
                        fname = url.rsplit('/', 1)[-1]
                if fname:
                    files_to_delete.append(os.path.join(OUTPUTS_DIR, fname))

        # 3. 逐个删除音频文件
        for fpath in files_to_delete:
            try:
                if os.path.exists(fpath):
                    os.remove(fpath)
                    system_logger.info(f"【任务队列】音频文件已删除: {fpath}")
                else:
                    system_logger.warning(f"【任务队列】音频文件不存在，跳过: {fpath}")
            except Exception as e:
                system_logger.warning(f"【任务队列】删除音频文件失败 {fpath}: {e}")

    async def delete_task(self, task_id: str, user_id: str, is_admin: bool = False) -> bool:
        """
        删除任务记录

        权限规则：
        - 管理员：可删任意任务
        - 失败类终态（failed/cancelled/retried）：任何人可删（避免跨用户残留任务占位）
        - 其他状态（queued/processing/completed）：仅本人可删

        Args:
            task_id: 任务ID
            user_id: 用户ID（用于权限验证）
            is_admin: 管理员可删任意用户的任务

        Returns:
            bool: 是否成功删除
        """
        task = self.tasks.get(task_id)
        if not task:
            return False

        # 管理员直接放行
        if is_admin:
            pass  # 跳过下列归属校验
        else:
            # 失败类终态：放开 user_id 校验，任何人可删
            public_deletable = task.status in (
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED.value,
                TaskStatus.RETRIED.value,
            )
            # 其他状态：仅本人可删
            if not public_deletable and task.user_id != user_id:
                return False
        
        # 如果任务还在等待中，先从等待列表移除
        if task.status == TaskStatus.QUEUED.value:
            async with self._lock:
                self._pending_list = [
                    (p, c, t) for p, c, t in self._pending_list
                    if t.task_id != task_id
                ]
        
        # 如果任务正在执行，不能删除
        if task.status == TaskStatus.PROCESSING.value:
            return False

        # 删除任务记录 json + 级联删除音频文件（联动）
        self._delete_task_files(task)

        # 从内存中移除
        del self.tasks[task_id]

        system_logger.info(f"【任务队列】任务已删除: {task_id}")
        return True
    
    def cleanup_failed_tasks(self) -> int:
        """
        清理所有失败类终态任务（failed/cancelled/retried），返回删除数量。

        与 delete_task 的权限规则一致：失败类终态任何人可删（避免跨用户残留任务占位），
        故此处不做 user_id 过滤；任务记录与音频文件联动删除（见 _delete_task_files）。
        """
        removable_statuses = (
            TaskStatus.FAILED.value,
            TaskStatus.CANCELLED.value,
            TaskStatus.RETRIED.value,
        )
        removed_count = 0

        for task_id, task in list(self.tasks.items()):
            if task.status in removable_statuses:
                try:
                    self._delete_task_files(task)
                    del self.tasks[task_id]
                    removed_count += 1
                except Exception as e:
                    system_logger.warning(f"【任务队列】清理失败任务出错 {task_id}: {e}")

        if removed_count > 0:
            system_logger.info(f"【任务队列】批量清理了 {removed_count} 个失败类终态任务（含音频）")
        return removed_count

    async def start_cleanup_scheduler(self, interval_hours: int = 24):
        """
        启动定时清理任务（默认关闭）。

        默认不自动清理任务记录/音频文件，避免「记录在、文件没了」的撕裂，
        也避免误删用户想保留的历史。如需启用，设环境变量 ENABLE_TASK_CLEANUP=1
        （注意：自动清理只删任务记录，不联动删音频，可能产生孤儿音频文件）。

        Args:
            interval_hours: 清理间隔（小时）
        """
        if not ENABLE_TASK_CLEANUP:
            system_logger.info("【任务队列】定时清理已禁用（保留所有任务记录与音频文件）")
            return

        async def _cleanup_loop():
            while self._running:
                try:
                    await asyncio.sleep(interval_hours * 3600)
                    if self._running:
                        self.cleanup_old_tasks(days=7)
                        system_logger.info("【任务队列】定时清理完成")
                except Exception as e:
                    system_logger.error(f"【任务队列】定时清理出错: {e}")

        self._cleanup_task = asyncio.create_task(_cleanup_loop())
        system_logger.info(f"【任务队列】定时清理已启动，间隔: {interval_hours}小时")
    
    def cleanup_old_tasks(self, days: int = 7):
        """
        清理旧任务记录（手动触发：管理接口 /tasks/cleanup 或并发管理接口）。

        删除指定天数前的任务记录，并联动删除其音频文件（含批量结果各段），
        保证「删记录必删音频」，避免撕裂。默认定时调度已关闭（见
        start_cleanup_scheduler 与模块级 ENABLE_TASK_CLEANUP），此函数不再被自动调用。

        Args:
            days: 保留天数
        """
        cutoff = datetime.now().timestamp() - (days * 24 * 3600)
        removed_count = 0

        for task_id, task in list(self.tasks.items()):
            try:
                task_time = datetime.fromisoformat(task.created_at).timestamp()
                if task_time < cutoff:
                    # 联动删除任务记录 json + 音频文件
                    self._delete_task_files(task)
                    # 从内存中移除
                    del self.tasks[task_id]
                    removed_count += 1
            except Exception as e:
                system_logger.warning(f"【任务队列】清理任务失败 {task_id}: {e}")

        if removed_count > 0:
            system_logger.info(f"【任务队列】清理了 {removed_count} 个旧任务（含音频）")


# 全局任务队列实例
task_queue = TaskQueue(max_workers=1)
