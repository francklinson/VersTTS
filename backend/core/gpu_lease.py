#!/usr/bin/env python3
"""GPU Arbiter —— 租约制选卡（P4，设计 §2.2b）。

现状：每个 supervisor 各自 nvidia-smi 选卡，竞态窗口 = 10s 缓存的运气。
目标：选卡决策集中到主服务，acquire 划走配额后并发请求立刻看到该卡不可用。

关键设计承诺（设计文档原话）：
  - 可用性优先降级：主服务不可达/超时(2s)时，supervisor 回退本地 gpu_picker
    现有逻辑。环境变量 GPU_LEASE=off 整体关闭。
  - 任意时刻摘掉控制面，系统行为回到现状。

决策算法继承 pick_free_gpu 全部语义：
  有效空闲(g) = nvidia-smi free(g) − Σ该卡未过期租约的 needed_mb − Σ该卡已确认占用的 needed_mb − 邻居数(g) × 2000MB

TTL 默认 900s（WORKER_READY_TIMEOUT 300s + 载入预算 600s）；
回收前对该卡做 nvidia-smi 复核：实测占用接近 needed_mb 视为租约事实存续，补录不抢占。

确认占用（confirmed，三轮评审终态）：
  worker 就绪后 _release_lease(confirm=True) 把租约转为「确认占用」，继续计入
  该卡额度扣除，消除「就绪释放后缓存窗口内下一个 acquire 用旧 free 基数把同一
  张卡再发一次」的超额路径。回收由实测驱动：宽限到期（CONFIRM_GRACE_TTL，
  从确认时刻起算）时复核该卡实测占用——已可见（≥ needed×0.9）立即回收（额度
  恢复实测语义，不双重扣减）；尚不可见（慢加载/缓存滞后）则续期保留预留。
  心跳 gpu_id=None、release_by_service（kill/unregister/驱逐）即时解除。
"""

import os
import time
import uuid
import asyncio
import threading

# 不 import backend 包链（本模块被 service_supervisor 间接引用，
# 与 config.py 同理用相对路径兜底）
import importlib.util as _ilu
_here = os.path.dirname(os.path.abspath(__file__))
if os.path.exists(os.path.join(_here, "gpu_picker.py")):
    _spec = _ilu.spec_from_file_location("_gpu_picker", os.path.join(_here, "gpu_picker.py"))
    _picker = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_picker)
    query_free_mb = _picker.query_free_mb
    query_total_mb = _picker.query_total_mb
    parse_candidates = _picker.parse_candidates
else:  # 理论不可达；防御式兜底
    query_free_mb = lambda force=False: ({}, {})
    query_total_mb = lambda: {}
    parse_candidates = lambda env_var="GPU_CANDIDATES": [0]

LEASE_ENABLED = os.environ.get("GPU_LEASE", "on").lower() != "off"
LEASE_TTL = int(os.environ.get("GPU_LEASE_TTL", "900"))
LEASE_RECHECK_RATIO = 0.9   # 实测占用 ≥ 90% × needed_mb → 租约事实存续
# 评审 2567602 #134：实测占用绝对下限提取为常量（原两处硬编码 8192，
# 换小卡机器只改一处会口径分裂）
LEASE_RECHECK_MIN_MB = int(os.environ.get("GPU_LEASE_RECHECK_MIN_MB", "8192"))
_NEIGHBOR_RESERVE_MB = int(os.environ.get("GPU_NEIGHBOR_RESERVE_MB", "2000"))


class LeaseState:
    __slots__ = ("lease_id", "service_id", "gpu_id", "needed_mb",
                 "expires_at", "acquired_at", "confirm_renews", "generation")

    def __init__(self, service_id, gpu_id, needed_mb, ttl, generation=0):
        self.lease_id = uuid.uuid4().hex[:12]
        self.service_id = service_id
        self.gpu_id = gpu_id
        self.needed_mb = needed_mb
        self.acquired_at = time.time()
        self.expires_at = self.acquired_at + ttl
        self.confirm_renews = 0
        self.generation = generation


# 确认占用宽限 TTL（三轮评审）：confirmed 的职责只是保护「worker 就绪 →
# nvidia-smi 实测值反映真实占用」之间的窗口。主回收机制是实测驱动：
# 宽限到期时实测复核——该卡实测占用已可见（≥ needed×0.9）→ 立即回收（占用
# 转由实测 free 唯一扣减，消除双重扣减的保守期）；尚不可见 → 续期一轮。
# 但「占用一直不可见」无法区分慢加载与实例已死（SIGKILL 后显存释放、实测
# 永远空闲），纯实测驱动会让死实例的 confirmed 无限续期——因此设续期上限
# CONFIRM_MAX_RENEWS：从未可见的记录最多续 N 轮后强制回收；任何时刻实测
# 可见都走回收分支，上限只兜「从未可见」的死实例。
CONFIRM_GRACE_TTL = int(os.environ.get("GPU_LEASE_CONFIRM_TTL", "600"))
CONFIRM_MAX_RENEWS = int(os.environ.get("GPU_LEASE_CONFIRM_MAX_RENEWS", "3"))
# 总量未知时过期 pending 的保守保留周期（七轮评审第 1 项）：
# 保留占额、短周期重试复核；总量恢复后按正常复核回收或续期。
LEASE_RECHECK_UNKNOWN_TTL = int(os.environ.get("GPU_LEASE_RECHECK_UNKNOWN_TTL", "60"))


class GpuArbiter:
    """线程安全租约仲裁器（acquire 请求来自线程池）。

    世代号（四轮评审第 1 项）：同服务名快速重启时，「旧清理请求误删新租约」
    的根因是按 service_id 清理无法区分世代。每次 acquire 为该服务递增
    generation；supervisor 持有租约期间携带该世代号，release(confirm=False)
    / release_by_service 都精确匹配世代——旧世代的迟到清理对新一代租约
    无操作。租约在 pending 期间也保留世代号，防止新旧 pending 串扰。
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._leases = {}          # {lease_id: LeaseState}
        self._confirmed = {}       # {service_id: LeaseState} 就绪转确认占用（评审第1项）
        self._generations = {}     # {service_id: int} 世代计数器

    # ---- 世代 ----

    def _next_generation_locked(self, service_id):
        gen = self._generations.get(service_id, 0) + 1
        self._generations[service_id] = gen
        return gen

    # ---- 过期清理（每次操作前惰性执行，无需独立循环）----

    def _purge_expired_locked(self, log=None):
        now = time.time()
        # 确认占用宽限到期：实测复核后决定回收还是续期（三轮评审第 2 项）。
        # 四轮评审第 2 项修正：
        # a) 实测占用用真实卡总量（query_total_mb）计算，不再假设 24000——
        #    48G 卡上固定 24000 会把「占用已可见」误判为不可见；
        # b) 复核判定加绝对下限 LEASE_RECHECK_MIN_MB（与过期租约复核同源）：低频小服务
        #    needed 2-3G 时，几百 MB 的邻居残留不应被判为「该服务占用可见」；
        # c) 同服务旧世代 confirmed：五轮评审终态为「拒绝而非清理」——
        #    活跃 confirmed（宽限期内）由携带 generation 的 release_by_service
        #    （kill/unregister）或宽限到期实测复核解除，acquire 不做世代清理
        #    （评审 2567602 #231：原注释与实现矛盾，按实现改写）。
        grace_expired = [s for s, l in self._confirmed.items()
                         if now - l.acquired_at >= CONFIRM_GRACE_TTL]
        if grace_expired:
            free, _ = query_free_mb(force=True)
            total = query_total_mb()
            for sid in grace_expired:
                lease = self._confirmed.pop(sid)
                # 五轮评审第 3 项：总量查询失败时不做可见性判定——
                # 回退公式 gpu_total = free + needed 会推出 actual_used ≡ needed，
                # 恒 ≥ needed×0.9，等于用假定值自我印证「回收安全」。保守处理：
                # 按不可见走续期/满额回收分支，宁可延迟回收也不用假数据证明。
                if lease.gpu_id in total:
                    gpu_total = total[lease.gpu_id]
                    actual_used = gpu_total - free.get(lease.gpu_id, gpu_total)
                    visible = (actual_used >= LEASE_RECHECK_MIN_MB
                               and actual_used >= lease.needed_mb * LEASE_RECHECK_RATIO)
                else:
                    visible = False
                    actual_used = -1   # 未知，仅日志占位
                if visible:
                    if log:
                        log.info(f"【GPU租约】{sid} 确认占用已被实测可见，回收 "
                                 f"(GPU{lease.gpu_id}, 实测 {actual_used}MB)")
                elif lease.confirm_renews >= CONFIRM_MAX_RENEWS:
                    # 从未可见且续期满额：实例大概率已死（SIGKILL 后显存释放）
                    if log:
                        log.info(f"【GPU租约】{sid} 确认占用从未可见且续期满额，强制回收 "
                                 f"(GPU{lease.gpu_id}, {lease.needed_mb}MB)")
                else:
                    # 占用尚未可见：续期一轮（从当下重新起算宽限）
                    lease.acquired_at = now
                    lease.confirm_renews += 1
                    self._confirmed[sid] = lease
                    if log:
                        log.info(f"【GPU租约】{sid} 占用尚未可见，确认宽限续期 "
                                 f"({lease.confirm_renews}/{CONFIRM_MAX_RENEWS}, "
                                 f"GPU{lease.gpu_id}, 实测 {actual_used}MB)")
        expired = [lid for lid, l in self._leases.items() if now >= l.expires_at]
        if expired:
            free, _ = query_free_mb(force=True)
            total = query_total_mb()
        for lid in expired:
            lease = self._leases.pop(lid)
            # 回收前复核：该卡实测占用接近 needed_mb → 租约事实存续，补录不抢占。
            # 复核本意是"租约持有者真在大块占用"(长加载中的 10-20GB 模型)。
            # 用绝对门槛而非 ratio：正常场景邻居残留只有几百 MB，
            # 而"过期但真实加载"的占用 ≥ 8GB。ratio 判定在 needed_mb 较小时
            # 会把「空闲卡上的过期租约」误判为事实存续（单测测5暴露）。
            # 七轮评审第 1 项：总量查询失败时**保留租约**（占额、拒绝超额），
            # 只续短周期反复重试复核——不能仅因查询失败就删掉预订：
            # 缓存未刷新时 free 是旧值，删掉旧租约会直接放行同卡第二个
            # 大租约（离线复现：24G 卡旧租约 10G 到期+总量失败+free=15000
            # → 10G 新申请被放行）。查询失败 ≠ 释放成功。
            # （五轮的"总量失败即回收"修法在六轮被推翻——它伪装成释放成功。）
            if lease.gpu_id not in total:
                lease.expires_at = now + LEASE_RECHECK_UNKNOWN_TTL
                self._leases[lid] = lease
                if log:
                    log.info(f"【GPU租约】{lease.service_id} 租约 {lid} 到期复核但总量未知，"
                             f"保守保留占额 ({LEASE_RECHECK_UNKNOWN_TTL}s 后重试)")
                continue
            gpu_total = total[lease.gpu_id]
            actual_used = gpu_total - free.get(lease.gpu_id, gpu_total)
            factually_alive = (actual_used >= LEASE_RECHECK_MIN_MB
                               and actual_used >= lease.needed_mb * LEASE_RECHECK_RATIO)
            if factually_alive:
                # 事实存续：延长租约而非释放（进程还活着，只是没续租）
                lease.expires_at = now + LEASE_TTL
                self._leases[lid] = lease
                if log:
                    log.info(f"【GPU租约】{lease.service_id} 在 GPU{lease.gpu_id} "
                             f"占用事实存续({actual_used}MB≥{lease.needed_mb}×0.9)，自动续期")
            else:
                if log:
                    log.info(f"【GPU租约】{lease.service_id} 租约 {lid} 到期回收 "
                             f"(GPU{lease.gpu_id}, {lease.needed_mb}MB)")

    def _reserved_mb_on_locked(self, gpu_id):
        """该卡上所有未过期租约 + 确认占用的 needed_mb 总和。"""
        reserved = sum(l.needed_mb for l in self._leases.values()
                       if l.gpu_id == gpu_id)
        reserved += sum(l.needed_mb for l in self._confirmed.values()
                        if l.gpu_id == gpu_id)
        return reserved

    # ---- API 实现 ----

    def acquire(self, service_id, needed_mb, exclude=None, gpu_count=1,
                candidates=None, log=None):
        """申请租约。成功返回 LeaseState；无可用卡返回 None（调用方 409）。

        五轮评审第 1 项：同服务名已存在**活跃**记录（未过期 pending 或
        宽限期内 confirmed）时拒绝新申请——申请阶段不能以清理代替加锁；
        并发的重复申请不该删掉第一个尚未结束的预订。调用方收到 None 后
        走 409/本地兜底路径。只有过期/满额的死记录才在申请时清理。
        单实例假设不再被依赖：两个并发 acquire 中第二个必然被拒，
        直到第一个完成释放或自然过期。
        """
        exclude = set(exclude or [])
        candidates = candidates if candidates is not None else parse_candidates()
        with self._lock:
            self._purge_expired_locked(log=log)
            # 五轮评审第 1 项：活跃记录 → 拒绝（而非清理）
            active_pending = [l for l in self._leases.values()
                              if l.service_id == service_id]
            if active_pending:
                if log:
                    log.info(f"【GPU租约】{service_id} 已有活跃 pending 租约 "
                             f"(gen {active_pending[0].generation})，拒绝重复申请")
                return None
            active_conf = self._confirmed.get(service_id)
            if active_conf is not None:
                if log:
                    log.info(f"【GPU租约】{service_id} 已有活跃确认占用 "
                             f"(GPU{active_conf.gpu_id}, {active_conf.needed_mb}MB)，"
                             f"拒绝重复申请（须先释放或等宽限过期）")
                return None
            free, neighbors = query_free_mb()
            if not free:
                return None
            # 单卡服务为主路径；gpu_count>1（drama3 双卡）预留接口
            best, best_margin = None, -10**9
            for g in set(candidates):
                if g in exclude or g not in free:
                    continue
                reserved = self._reserved_mb_on_locked(g)
                eff_free = free[g] - reserved - neighbors.get(g, 0) * _NEIGHBOR_RESERVE_MB
                if eff_free < needed_mb:
                    continue
                if eff_free > best_margin:
                    best, best_margin = g, eff_free
            if best is None:
                return None
            gen = self._next_generation_locked(service_id)
            lease = LeaseState(service_id, best, needed_mb, LEASE_TTL, generation=gen)
            self._leases[lease.lease_id] = lease
            return lease

    def release(self, lease_id, confirm=False, generation=None):
        """释放/确认租约。confirm=True（worker 就绪路径）：转为确认占用继续扣
        额度，直到实测可见/心跳 gpu_id=None / release_by_service；
        confirm=False（进程死亡路径）：直接删除。
        generation 非空时精确匹配世代——旧世代的迟到请求对新世代无操作
        （四轮评审第 1 项）。"""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return {"success": True}   # 幂等：不存在即无操作
            if generation is not None and lease.generation != generation:
                return {"success": True}   # 迟到的旧世代请求：不碰新世代租约
            self._leases.pop(lease_id, None)
            if confirm:
                # 宽限从确认时刻起算（三轮评审第 2 项）：归一化路径同理
                lease.acquired_at = time.time()
                self._confirmed[lease.service_id] = lease
        return {"success": True}

    def note_heartbeat(self, service_id, gpu_id, model_loaded=False, generation=None):
        """心跳联动（二轮评审第 3 项归一化）：
        - gpu_id=None：worker 空闲卸载/退出 → 解除 confirmed；**携带 generation
          时**才精确匹配清理同名 pending（八轮评审第 1 项：未区分实例的空
          心跳不能获得删 pending 的写权限——旧实例的迟到空心跳不得清掉新
          一代的保护；未携带世代时只清 confirmed，pending 恢复路径退回
          kill 补发 + TTL）；清理只作用于匹配世代的记录；
        - model_loaded 且 confirmed 无记录但 _leases 有该服务的租约：
          confirm 请求曾超时/丢失 → 租约就地转 confirmed（60s 心跳内自动补齐，
          不再依赖 TTL 复核；复核对小模型 needed<8G 永不续期会直接丢统计）；
        - 换卡重载（gpu_id 变化）：迁移 confirmed 记录。
        pending→confirmed 的宽限从确认时刻（当下）重新起算（三轮评审第 2 项）。"""
        with self._lock:
            cur = self._confirmed.get(service_id)
            if gpu_id is None:
                if cur is not None:
                    # 有世代时精确匹配（旧实例的空心跳不能清新实例的 confirmed）
                    if generation is not None and cur.generation != generation:
                        return
                    del self._confirmed[service_id]
                if generation is not None:
                    # 仅携带身份的心跳可清 pending，且只清匹配世代
                    for lid in [lid for lid, l in self._leases.items()
                                if l.service_id == service_id
                                and l.generation == generation]:
                        self._leases.pop(lid)
                return
            if cur is not None and generation is not None \
                    and cur.generation != generation:
                # 心跳身份与 confirmed 世代不符：旧实例心跳，忽略（不清不迁）
                return
            if cur is None and model_loaded:
                for lid, l in list(self._leases.items()):
                    if l.service_id == service_id:
                        # 携带世代时精确匹配
                        if generation is not None and l.generation != generation:
                            continue
                        self._leases.pop(lid)
                        l.acquired_at = time.time()
                        self._confirmed[service_id] = l
                        break
            elif cur is not None and str(gpu_id) != str(cur.gpu_id):
                cur.gpu_id = int(gpu_id)
                cur.acquired_at = time.time()   # 换卡 = 新一轮确认窗口

    def current_generation(self, service_id):
        """该服务在仲裁器侧的当前世代（pending 或 confirmed 任一）。
        九轮评审第 1 项：注册表写入身份前向仲裁器核对——仲裁器是租约
        身份的事实源，旧心跳的世代不得覆盖它。无任何记录返回 None。"""
        with self._lock:
            for l in self._leases.values():
                if l.service_id == service_id:
                    return l.generation
            cur = self._confirmed.get(service_id)
            if cur is not None:
                return cur.generation
            return None

    def heartbeat_lease(self, lease_id, extend_seconds=300):
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return {"success": False, "detail": "租约不存在或已过期"}
            lease.expires_at = max(lease.expires_at,
                                   time.time() + extend_seconds)
            return {"success": True, "expires_at": lease.expires_at}

    def release_by_service(self, service_id, generation=None, force=False):
        """按 service_id 清租（防 lease_id 丢失泄漏）；同时解除确认占用
        （如 supervisor 主动退出、OOM 驱逐）。

        五轮评审第 2 项：generation=None 的旧格式清理**只能删死记录**
        （已过期的 pending、宽限满额从未可见的 confirmed），活跃记录必须
        携带世代号精确匹配才能删除——兼容旧格式的调用方不再拥有删除
        新一代活跃租约的权限。持有世代号的调用方（supervisor kill 路径）
        默认精确匹配；确知实例已死的强制清理（如主服务停止全部子服务）
        可传 force=True 走全量语义。"""
        now = time.time()
        with self._lock:
            if generation is not None:
                # 精确世代匹配：只清理属于该世代的记录
                for lid, l in list(self._leases.items()):
                    if l.service_id == service_id and l.generation == generation:
                        self._leases.pop(lid)
                cur = self._confirmed.get(service_id)
                if cur is not None and cur.generation == generation:
                    del self._confirmed[service_id]
                return {"success": True}
            if force:
                # 显式授权的全量清理（确知实例已死的管理操作）
                for lid in [lid for lid, l in self._leases.items()
                            if l.service_id == service_id]:
                    self._leases.pop(lid)
                self._confirmed.pop(service_id, None)
                return {"success": True}
            # 旧格式（未携带世代号）：只清死记录，活跃记录不动
            removed = []
            for lid, l in list(self._leases.items()):
                if l.service_id == service_id and now >= l.expires_at:
                    self._leases.pop(lid)
                    removed.append(lid)
            cur = self._confirmed.get(service_id)
            if (cur is not None
                    and cur.confirm_renews >= CONFIRM_MAX_RENEWS
                    and now - cur.acquired_at >= CONFIRM_GRACE_TTL):
                # 宽限满额且从未可见：死记录，可清
                del self._confirmed[service_id]
                removed.append("confirmed")
            return {"success": True, "removed": removed}

    def snapshot(self):
        """调试/设备页视图。"""
        now = time.time()
        with self._lock:
            return {
                "enabled": LEASE_ENABLED,
                "ttl": LEASE_TTL,
                "leases": [
                    {"lease_id": l.lease_id, "service_id": l.service_id,
                     "gpu_id": l.gpu_id, "needed_mb": l.needed_mb,
                     "expires_in": int(l.expires_at - now)}
                    for l in self._leases.values()
                ],
                "confirmed": [
                    {"service_id": l.service_id,
                     "gpu_id": l.gpu_id, "needed_mb": l.needed_mb}
                    for l in self._confirmed.values()
                ],
            }


arbiter = GpuArbiter()
