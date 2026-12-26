#!/usr/bin/env python3
"""统一集群管理控制面（设计文档 §2.2）—— P2 阶段：catalog 读消费。

P2 职责（本文件当前范围）：
  - Catalog API：加载 services/catalog.yaml，提供 addr()/url() 查询
  - config.py 的 XXX_HOST/XXX_PORT 常量从本模块生成（30 处 import 不动）
  - task_handlers.py 的 URL 拼装换 catalog.url()

P3 职责（后续）：Registry v2 持久化 + 对账循环 + audiocpp 代理心跳迁入。
P4 职责（后续）：GPU 租约仲裁。

优先级约定（防 shell 空串坑，与 start_server.sh 一致）：
  环境变量显式设置且非空 > 目录声明值；空串视同未设置。
"""

import os
import time
from functools import lru_cache

import yaml

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CATALOG_PATH = os.path.join(_PROJECT_ROOT, "services", "catalog.yaml")


@lru_cache(maxsize=1)
def _load():
    """解析 catalog.yaml。lru_cache 保证每进程一次（进程内值不再受文件后续修改影响）。"""
    with open(CATALOG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _env_nonempty(name):
    """环境变量非空才返回值（空串视同未设置——shell 空串坑）。"""
    v = os.environ.get(name)
    return v if v else None


class Catalog:
    """只读服务目录访问器。"""

    def __init__(self, data=None):
        self._data = data if data is not None else _load()
        self._defaults = self._data.get("defaults", {})
        self._by_id = {s["id"]: s for s in self._data.get("services", [])}

    # ---- 基础查询 ----

    def get(self, sid):
        """取单个服务条目（dict）。不存在抛 KeyError。"""
        if sid not in self._by_id:
            raise KeyError(f"catalog: 服务 '{sid}' 不存在")
        return self._by_id[sid]

    def all(self):
        """全部条目列表。"""
        return list(self._by_id.values())

    def ids(self):
        return list(self._by_id.keys())

    def field(self, sid, dotted, default=None):
        """读字段，支持 'gpu.needed_mb' 点路径。"""
        v = self.get(sid)
        for part in dotted.split("."):
            v = v.get(part) if isinstance(v, dict) else None
            if v is None:
                return default
        return v

    def env_field(self, sid, dotted, env_key=None, default=None):
        """读字段并支持环境变量覆盖（评审 2567602 高危：field() 不读环境
        变量、缺失静默 None，导致部署覆盖能力失效 + 后续 int()/URL 拼装
        TypeError）。
        优先级：非空环境变量 > 目录值 > default。
        全部缺失且无 default 时显式抛 KeyError（与 port() 行为一致，
        不静默返回 None）。"""
        if env_key is None:
            env_key = f"{sid.upper().replace('-', '_')}_{dotted.split('.')[-1].upper()}"
        raw = _env_nonempty(env_key)
        if raw is not None:
            return int(raw) if str(raw).isdigit() else raw
        v = self.field(sid, dotted, default=None)
        if v is not None:
            return v
        if default is not None:
            return default
        raise KeyError(f"catalog: '{sid}' 缺少 '{dotted}' 且未设置 {env_key}")

    # ---- P2 核心：地址与 URL ----

    def host(self, sid):
        """服务主机。优先级：非空环境变量 > 目录 > 默认 127.0.0.1。"""
        svc = self.get(sid)
        env_key = f"{sid.upper().replace('-', '_')}_HOST"
        return (_env_nonempty(env_key)
                or svc.get("host")
                or self._defaults.get("host", "127.0.0.1"))

    def port(self, sid):
        """服务对外端口。优先级同上；必须是 int。"""
        svc = self.get(sid)
        env_key = f"{sid.upper().replace('-', '_')}_PORT"
        raw = (_env_nonempty(env_key) or svc.get("port"))
        if raw is None:
            raise KeyError(f"catalog: '{sid}' 无 port 声明")
        return int(raw)

    def addr(self, sid):
        """(host, port) 元组——config.py 常量生成用。"""
        return self.host(sid), self.port(sid)

    def base_url(self, sid):
        """http://host:port 基地址——handler URL 拼装用。"""
        h, p = self.addr(sid)
        return f"http://{h}:{p}"

    def url(self, sid, path):
        """拼业务 URL：catalog.url('voxcppm', '/tts') → http://127.0.0.1:8313/tts"""
        if not path.startswith("/"):
            path = "/" + path
        return self.base_url(sid) + path

    def worker_port(self, sid):
        """supervisor/sidecar 的 worker 端口（service_supervisor 用）。"""
        svc = self.get(sid)
        env_key = f"{sid.upper()}_WORKER_PORT"
        raw = _env_nonempty(env_key) or svc.get("worker_port")
        if raw is None:
            raise KeyError(f"catalog: '{sid}' 无 worker_port 声明")
        return int(raw)

    # ---- 便捷：常用群体 ----

    def active(self):
        """非 retired 条目。"""
        return [s for s in self.all() if s.get("kind") != "retired"]

    def retired(self):
        return [s for s in self.all() if s.get("kind") == "retired"]


# 模块级单例（config.py / task_handlers 的消费入口）
catalog = Catalog()


# =====================================================================
# Registry v2 —— 持久化服务注册表 + 状态机 + 对账循环（P3，设计 §2.2a）
# =====================================================================
# 路由签名与响应格式不变（backend/routers/services.py 内部改走本类），
# 子服务心跳客户端零改动。
#
# 状态机：
#   loading ──(心跳 model_loaded=true)──► loaded ──(空闲卸载/驱逐)──► idle
#      │                                     │
#      └──(心跳停止 >3×间隔)──────────► stale ──(再超 600s)──► 清除+事件
#   主服务重启后所有条目 suspect，首次心跳确认恢复正常态。
#
# 存储：run/registry.json 整文件原子写（tmp + rename），30 条 dict 量级。

import json
import random
import threading

_REGISTRY_PATH = os.path.join(_PROJECT_ROOT, "run", "registry.json")
_HB_STALE_AFTER = 3 * 60       # 3 × 默认心跳间隔 60s
_STALE_PURGE_AFTER = 600       # stale 再超 10 分钟 → 清除
_RECONCILE_INTERVAL = 30       # 对账循环周期
_PROBE_INTERVAL = 600          # 主动探测周期（10 分钟）
_PROBE_SAMPLES = 3             # 每轮抽探测的 loaded 服务数

_VALID_STATES = {"loading", "loaded", "idle", "stale", "suspect"}


class RegistryV2:
    """线程安全（心跳来自线程池 + 对账循环在事件循环）的持久化注册表。"""

    def __init__(self, path=_REGISTRY_PATH):
        self._path = path
        self._lock = threading.RLock()
        self._entries = {}
        self._events = []           # 最近 200 条事件（/cluster/events 消费）
        self._last_probe_ts = 0.0
        self._load()

    # ---- 持久化 ----

    def _load(self):
        try:
            with open(self._path, encoding="utf-8") as f:
                data = json.load(f)
            # 版本兼容：v1 无 state 字段 → 全部标 suspect 等心跳确认
            for sid, info in data.get("entries", {}).items():
                info.setdefault("state", "suspect")
                if info["state"] not in _VALID_STATES:
                    info["state"] = "suspect"
                self._entries[sid] = info
        except (FileNotFoundError, json.JSONDecodeError):
            pass  # 首次运行/文件损坏 → 空表起步

    def _persist_locked(self):
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 2, "entries": self._entries}, f,
                      ensure_ascii=False, indent=1)
        os.replace(tmp, self._path)   # 原子写

    def _log_event_locked(self, kind, service_id, detail=""):
        self._events.append({
            "time": time.time(), "kind": kind,
            "service_id": service_id, "detail": detail,
        })
        if len(self._events) > 200:
            del self._events[:len(self._events) - 200]

    # ---- 路由层操作（签名与旧 _service_registry 语义对齐）----

    def register(self, service_id, host, port, gpu_id=None):
        with self._lock:
            prev = self._entries.get(service_id)
            self._entries[service_id] = {
                "host": host, "port": port, "gpu_id": gpu_id,
                "model_loaded": False, "vram_used_mb": 0,
                "last_used_time": None,
                "last_heartbeat": time.time(),
                "state": "loading",
            }
            self._persist_locked()
            kind = "re-register" if prev else "register"
            self._log_event_locked(kind, service_id,
                                   f"{host}:{port} gpu={gpu_id}")

    def unregister(self, service_id):
        with self._lock:
            if service_id in self._entries:
                self._entries.pop(service_id)
                self._persist_locked()
                self._log_event_locked("unregister", service_id)

    def heartbeat(self, service_id, *, model_loaded=False, current_version=None,
                  vram_used_mb=0, last_used_time=None, idle_timeout=900,
                  gpu_id=None, host=None, port=None, generation=None):
        """心跳：自动注册 + 状态转移 + 落盘。返回 dict（响应体）。"""
        now = time.time()
        with self._lock:
            e = self._entries.get(service_id)
            if e is None:
                e = {"host": host or "unknown", "port": port or 0,
                     "gpu_id": gpu_id}
                self._entries[service_id] = e
            # 状态转移
            old_state = e.get("state", "suspect")
            prev_gpu = e.get("gpu_id")
            if model_loaded:
                new_state = "loaded"
            elif e.get("model_loaded"):     # 从 loaded → idle（被卸载）
                new_state = "idle"
            elif old_state in ("suspect", "stale"):
                new_state = "loading"       # 恢复心跳 → 正常态
            else:
                new_state = old_state       # idle/loading 保持
            # 「历史使用时间」与「当前驻留占用」分开（评审 20261221 第 3 项）：
            # 空闲卸载（gpu_id=None）清掉 last_used_time——否则该服务带着旧时间戳
            # 出现在按 gpu 过滤前的全局 LRU 视图里；加载状态（model_loaded）
            # 且 gpu 从 None/旧卡变为新卡时重置为当前时间——否则它以上一次
            # 驻留的旧时间参与新卡的驱逐排序，污染 LRU 顺序。
            if gpu_id is None:
                last_used_time = None
            elif model_loaded and (prev_gpu is None
                                   or str(gpu_id) != str(prev_gpu)):
                last_used_time = now
            e.update({
                "model_loaded": model_loaded,
                "current_version": current_version,
                "vram_used_mb": vram_used_mb,
                "last_used_time": last_used_time,
                "idle_timeout": idle_timeout,
                "last_heartbeat": now,
                "gpu_id": gpu_id,
                "state": new_state,
            })
            if generation is not None and model_loaded:
                # 七轮评审第3项：记录租约世代号，驱逐时按实例身份精确清理。
                # 八轮评审第2项：仅加载状态的心跳更新身份——旧实例退出时的
                # 空心跳（model_loaded=False）不得把注册表的 generation 覆盖
                # 回旧世代（当前持有者是新一代时，旧心跳刷新字段会让驱逐
                # 拿到错误身份）。
                e["generation"] = generation
            if host:
                e["host"] = host
            if port:
                e["port"] = port
            self._persist_locked()
            if old_state == "suspect":
                self._log_event_locked("recover", service_id,
                                       f"suspect → {new_state}")
        return {"success": True}

    def mark_unloaded(self, service_id):
        """驱逐/卸载后同步状态（保持路由层兼容）。"""
        with self._lock:
            e = self._entries.get(service_id)
            if e is not None:
                e["model_loaded"] = False
                e["vram_used_mb"] = 0
                if e.get("state") == "loaded":
                    e["state"] = "idle"
                self._persist_locked()

    def pop(self, service_id, default=None):
        """兼容旧代码 _service_registry.pop(sid, None)。"""
        with self._lock:
            if service_id in self._entries:
                v = self._entries.pop(service_id)
                self._persist_locked()
                return v
            return default

    # ---- 对账 ----

    def reconcile_tick(self):
        """单次对账：心跳超龄 → stale；stale 超时 → 清除。返回事件数。"""
        now = time.time()
        events = 0
        with self._lock:
            for sid in list(self._entries):
                e = self._entries[sid]
                age = now - e.get("last_heartbeat", now)
                state = e.get("state", "suspect")
                if state == "stale":
                    if now - e.get("stale_since", now) > _STALE_PURGE_AFTER:
                        self._entries.pop(sid)
                        self._log_event_locked(
                            "purge", sid,
                            f"stale 超 {_STALE_PURGE_AFTER}s 清除 "
                            f"(gpu={e.get('gpu_id')})")
                        events += 1
                elif state != "suspect" and age > _HB_STALE_AFTER:
                    e["state"] = "stale"
                    e["stale_since"] = now
                    self._log_event_locked(
                        "stale", sid, f"心跳超龄 {int(age)}s → stale")
                    events += 1
            if events:
                self._persist_locked()
        return events

    def probe_candidates(self):
        """抽 _PROBE_SAMPLES 个 loaded 服务做主动探测。"""
        with self._lock:
            loaded = [sid for sid, e in self._entries.items()
                      if e.get("state") == "loaded"]
        random.shuffle(loaded)
        return loaded[:_PROBE_SAMPLES]

    def probe_fail(self, service_id):
        """主动探测失败 → stale。"""
        with self._lock:
            e = self._entries.get(service_id)
            if e is not None and e.get("state") == "loaded":
                e["state"] = "stale"
                e["stale_since"] = time.time()
                self._log_event_locked("probe-fail", service_id,
                                       "主动探测失败 → stale")
                self._persist_locked()

    # ---- 查询（旧路由 /list /status 兼容视图）----

    def snapshot(self):
        """/list 等价视图（含 heartbeat_age）。"""
        now = time.time()
        with self._lock:
            return {sid: {**info,
                          "heartbeat_age": int(now - info.get("last_heartbeat", now))}
                    for sid, info in self._entries.items()}

    def get(self, service_id):
        with self._lock:
            return self._entries.get(service_id)

    def events(self, limit=50):
        with self._lock:
            return list(self._events[-limit:])

    # ---- dict 兼容协议 ----
    # 旧代码（驱逐逻辑、lifespan 代理心跳、system.py 总览）直接对注册表做
    # dict 操作。实现 Mapping 常用接口，调用点零改动。
    # 注意：直接 __setitem__ 写入不走状态机与持久化——仅限代理心跳这种
    # 全量覆盖场景（写完立即手动 persist）。

    def __getitem__(self, sid):
        with self._lock:
            return self._entries[sid]

    def __setitem__(self, sid, value):
        with self._lock:
            self._entries[sid] = value
            self._persist_locked()

    def __contains__(self, sid):
        with self._lock:
            return sid in self._entries

    def __len__(self):
        with self._lock:
            return len(self._entries)

    def items(self):
        with self._lock:
            return list(self._entries.items())

    def keys(self):
        with self._lock:
            return list(self._entries.keys())

    def values(self):
        with self._lock:
            return list(self._entries.values())


# 模块级单例
registry = RegistryV2()
