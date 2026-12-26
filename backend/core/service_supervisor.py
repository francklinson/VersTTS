#!/usr/bin/env python3
"""子服务子进程隔离的通用 supervisor 库（fcosyvoice 模式推广）。

背景：动态选卡每次换卡会在旧卡上留一份 ~400MB CUDA 上下文，进程内无法销毁
（CUDA 无运行中销毁 context 的安全 API），只有进程退出才回收。解法：模型
加载/推理跑在 worker 子进程里，卸载 = 杀子进程，上下文彻底归零。

结构（照抄 fcosyvoice_service.py 已验证的 supervisor/worker 二层）：
  supervisor 进程（对外端口不变，不 import torch，~0 显存）
    ├─ 懒加载：首个业务请求到达时选卡（gpu_picker 查询原语）+ spawn worker
    ├─ 透明转发全部业务端点到 worker
    ├─ 空闲 IDLE_TIMEOUT 杀 worker（释放整卡）
    ├─ 心跳上报（nvidia-smi 按进程树统计，含 idle_timeout 倒计时字段）
    └─ /model/unload = 杀 worker（OOM 驱逐链路语义不变）
  worker 子进程（动态端口 8400-8499）
    └─ 各服务现有 FastAPI 业务逻辑（`*_service.py --worker` 分叉入口）

worker 崩溃处理：ensure_loaded 时探测 worker 存活，死了自动重新拉起
（respawn-on-demand），业务请求无感知。
"""

import asyncio
import logging
import os
import signal
import subprocess
import threading
import time
from contextlib import asynccontextmanager

import requests

# 动态 worker 端口池（对外 supervisor 端口 8300-8319 不变）
# 端口分配：显式静态表（每个服务一个固定 worker 端口），不再哈希取模。
# 哈希取模版本在 21 个服务里出现了真实冲突（seedvc/meanvc 同哈希 8400+sum%99=8440），
# 冲突时第二个服务顺序探测 +1 拿到相邻端口，端口号变得不可预测、排障困难。
# 静态表：确定性最强，端口可以在文档/防火墙/排障时直接按服务名索引。
WORKER_PORT_RANGE = (8400, 8499)
# P2（统一集群管理）：worker 端口静态表删除，唯一事实源改 services/catalog.yaml。
# 加载方式与 backend/config.py 相同（importlib 直载绕开 backend/__init__ 包链，
# 本模块被 19 个子服务 lazy import，不能再加深依赖链）。
def _load_catalog():
    import importlib.util as ilu
    import os as _os
    _p = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "cluster.py")  # 同级文件
    _spec = ilu.spec_from_file_location("_verstts_cluster", _p)
    _m = ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_m)
    return _m.catalog

def _worker_port_table():
    """从目录构建 {service_id: worker_port}（含 retired 历史值，防回滚期端口撞号）。"""
    cat = _load_catalog()
    return {s["id"]: s["worker_port"] for s in cat.all() if "worker_port" in s}

WORKER_PORT_TABLE = _worker_port_table()
_last_gpu_snapshot = None  # 最近一次选卡的空闲显存快照 {gpu_id: free_mb}，供 503 报错附详情
WORKER_READY_TIMEOUT = int(os.environ.get("WORKER_READY_TIMEOUT", "300"))
# supervisor 转发单条业务请求的超时（秒）。约定：必须大于主服务 task_queue
# 对同一引擎单条生成的最大预算（_TASK_TIMEOUT_PER_UNIT 最大值 240s + BASE 120s），
# 否则 supervisor 先 504 而主服务还在等，任务误判失败但 worker 仍在推理。
# 可按服务经环境变量 SUPERVISOR_PROXY_TIMEOUT 覆盖。
PROXY_TIMEOUT = int(os.environ.get("SUPERVISOR_PROXY_TIMEOUT", "1800"))


def _port_free(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) != 0


def alloc_worker_port(service_name: str) -> int:
    """静态表优先；表外服务（新接入未登记者）回退到池内顺序探测。"""
    preferred = WORKER_PORT_TABLE.get(service_name)
    if preferred is not None and _port_free(preferred):
        return preferred
    base, top = WORKER_PORT_RANGE
    for p in range(base, top + 1):
        if p not in WORKER_PORT_TABLE.values() and _port_free(p):
            if preferred is not None:
                # 静态端口被占：大概率是上次 worker 未死。顺序兜底但留痕，
                # 排障时能从日志直接看出端口漂移。
                logging.getLogger(f"{service_name}_supervisor").warning(
                    f"【{service_name}-supervisor】静态端口 {preferred} 被占，"
                    f"探测兜底使用 {p}（旧 worker 可能未死，建议检查）")
            return p
    raise RuntimeError(f"worker 端口池 {WORKER_PORT_RANGE} 耗尽")


class WorkerProc:
    """worker 子进程生命周期管理（移植自 fcosyvoice 的 _spawn/_kill）。"""

    def __init__(self, service_name: str, script_path: str,
                 needed_mb: int, logger=None,
                 python_bin: str = None, spawn_env: dict = None):
        self.service_name = service_name
        self.script_path = script_path          # *_service.py 本体（--worker 分叉）
        self.needed_mb = needed_mb              # 选卡门槛
        self.python_bin = python_bin or os.environ.get("WORKER_PYTHON", "python")
        self.spawn_env_extra = spawn_env or {}  # 服务特有环境（如 YUE_VENV）
        self.logger = logger or _default_logger(service_name)
        self.proc = None            # Popen
        self.port = None            # worker 监听端口
        self.gpu_id = None          # 当前占用的物理卡号
        self.last_used = None       # 最后一次成功转发的时间
        # 十/十一轮评审：租约状态机的并发保护锁。
        # 状态与身份的每次读写都在锁内完成；响应写回按「身份匹配 + 终态
        # 证据」判定（见 _release_lease），不依赖可变的当前槽位或单一序号。
        self._lease_lock = threading.Lock()
        # 十一轮评审第 1 项：kill 入口冻结的被杀实例身份快照。
        # model_unload 回执、心跳补发、kill 重试都用它，不读可变槽位
        # _lease_gen（kill 在途期间新 worker 可能已置位 gen2）。
        self._killed_gen = None
        # 十二轮评审第 1 项：清理请求未确认送达的世代集合。
        # 换代（新租约生效）**不清除**该集合——旧实例的服务端记录仍待清理，
        # 凭证不能被一次新一代接管抹掉；仅在送达成功时移除对应世代。
        # 下一次 kill 对集合内全部世代 + 本次被杀实例一并补发。
        self._unconfirmed_gens = set()

    # ---- 存活/就绪探测 ----

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ready(self) -> bool:
        """worker 业务 app 起来即算就绪（模型懒加载由 worker 内部处理）。

        端点固定 /health——各 worker（原服务 FastAPI）本就有。
        """
        if not self.alive():
            return False
        try:
            return requests.get(f"http://127.0.0.1:{self.port}/health",
                                timeout=3).status_code == 200
        except Exception:
            return False

    def model_loaded(self) -> bool:
        """worker 内权重是否真正载入（心跳上报专用）。

        worker 的 /health 自带 model_loaded 字段（权重真实状态）。
        不得用 ready() 代替：worker app 已起但权重还在加载时，
        ready()=True 会让心跳谎报已加载——加载中触发 OOM 驱逐时
        本服务会被主服务误选为驱逐对象，把自己正在加载的 worker 杀掉。
        worker 不响应/字段缺失时回退 ready()（保持可用性优先）。
        """
        if not self.alive():
            return False
        try:
            r = requests.get(f"http://127.0.0.1:{self.port}/health",
                             timeout=3).json()
            if "model_loaded" in r:
                return bool(r["model_loaded"])
        except Exception:
            pass
        return self.ready()

    # ---- 选卡与拉起 ----

    def _pick_gpu(self):
        """加载前动态选卡（不 import torch，仅查空闲显存）。

        用 gpu_picker 的查询原语按文件路径加载（supervisor 不依赖 backend 包）；
        候选列表由 start_server.sh 通过 GPU_CANDIDATES 注入（全卡），不设限。
        """
        import importlib.util
        # service_supervisor.py 位于 <root>/backend/core/，root 上溯三层
        root = os.environ.get("PROJECT_ROOT",
                              os.path.dirname(os.path.dirname(os.path.dirname(
                                  os.path.abspath(__file__)))))
        spec = importlib.util.spec_from_file_location(
            "gpu_picker", os.path.join(root, "backend", "core", "gpu_picker.py"))
        picker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(picker)
        candidates = picker.parse_candidates()

        # ==== P4 GPU 租约主路径（设计 §2.2b）====
        # 先向主服务申请租约（决策集中，竞态窗口为零）；
        # 主服务不可达/超时(2s)/GPU_LEASE=off 时回退本地 picker（可用性优先降级，
        # 任意时刻摘掉控制面，系统行为回到现状）。
        # 六轮评审第 2 项：仲裁器明确拒绝（409）时 raise RuntimeError，
        # 不走本地兜底——避免被拒实例无租约在已满的卡上启动。
        try:
            gpu = self._try_lease_acquire(root, candidates)
        except RuntimeError as e:
            if str(e) == "GPU_LEASE_REJECTED":
                raise RuntimeError(
                    f"GPU 租约被仲裁器拒绝：{self.service_name} 已有活跃租约或无可用卡。"
                    f"请等待现有实例释放，或联系管理员释放 GPU 显存")
            raise
        if gpu is not None:
            return gpu

        # ==== 兜底路径：本地 gpu_picker（原逻辑原样保留）====
        free, neighbors = picker.query_free_mb()
        global _last_gpu_snapshot
        _last_gpu_snapshot = dict(free)
        gpu = picker.pick_free_gpu(self.service_name, self.needed_mb, candidates)
        if gpu is not None:
            self.logger.info(
                f"【{self.service_name}-supervisor】选卡(本地兜底): 候选 {candidates} → GPU {gpu} "
                f"(空闲 {free.get(gpu, '?')}MB, 邻居 {neighbors.get(gpu, 0)}个, "
                f"需 {self.needed_mb}MB)")
        return gpu

    def _try_lease_acquire(self, root, candidates):
        """P4：向主服务申请 GPU 租约。成功返回物理卡号；不可用返回 None 走兜底。
        租约 id 存 self._lease_id，worker 加载完成（health ready）后由
        _release_lease() 释放；异常退出时靠 TTL 到期自动回收。"""
        main_port = os.environ.get("MAIN_PORT", "8006")
        main_scheme = os.environ.get("MAIN_SCHEME", "https")
        import urllib.request, json as _json
        url = (f"{main_scheme}://127.0.0.1:{main_port}/services/gpu/acquire")
        payload = _json.dumps({
            "service_id": self.service_name,
            "needed_mb": self.needed_mb,
            "candidates": candidates,
        }).encode()
        try:
            req = urllib.request.Request(url, data=payload,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=2) as resp:
                # 九轮评审第 2 项：显式校验状态码与身份三元组——
                # 201/5xx 带 JSON 正文、200 缺 lease_id/generation 都不是有效租约，
                # 不能置 _ever_lected=True 形成无租约启动路径。
                if resp.status != 200:
                    self.logger.info(
                        f"【{self.service_name}-supervisor】租约响应状态异常"
                        f"({resp.status})，视为不可用")
                    return None
                data = _json.loads(resp.read())
            gpu = data.get("gpu_id")
            lease_id = data.get("lease_id")
            lease_gen = data.get("generation")
            if gpu is None or not lease_id or lease_gen is None:
                # 缺任一身份字段：不是有效租约，走兜底（不置本地标识）
                self.logger.info(
                    f"【{self.service_name}-supervisor】租约响应缺身份字段"
                    f"(gpu={gpu}, lease={lease_id}, gen={lease_gen})，视为不可用")
                return None
            self._lease_id = lease_id
            self._lease_gen = lease_gen   # 世代号（四轮评审第1项）
            self._ever_leased = True   # kill 时按 service_id 释放（二轮评审第2项）
            self._lease_state = "held"   # 九轮评审第3项：显式状态机
            # 十一轮评审第1项：新租约生效即旧实例回执槽失效——
            # model_unload 的回执此后只反映新实例。
            # 十二轮评审第1项：_unconfirmed_gens **不清**——旧实例的服务端
            # 记录仍待清理，凭证不能被一次新一代接管抹掉（评审复现：
            # confirm 已送达服务端 + kill 清理被跳过 + 新租约抹掉凭证 →
            # 服务端记录无人清理）。
            self._killed_gen = None
            self.logger.info(
                f"【{self.service_name}-supervisor】选卡(租约): GPU {gpu} "
                f"(lease {self._lease_id}, gen {self._lease_gen}, 需 {self.needed_mb}MB)")
            return gpu
        except urllib.error.HTTPError as e:
            if e.code == 409:
                # 六轮评审第 2 项：仲裁器明确拒绝（同名活跃租约/无可用卡）——
                # 不能降级为本地选卡无租约启动，那会在已满的卡上再起一个实例。
                # 直接失败，调用方走与"无可用卡"一致的报错路径。
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")[:200]
                except Exception:
                    pass
                self.logger.info(
                    f"【{self.service_name}-supervisor】租约被仲裁器拒绝(409: {detail})，"
                    f"不回退本地选卡")
                raise RuntimeError("GPU_LEASE_REJECTED")
            # 其他状态码（5xx 等）→ 仲裁器自身故障，可用性优先回退本地兜底
            self.logger.info(f"【{self.service_name}-supervisor】租约服务异常({e})，回退本地选卡")
            return None
        except Exception as e:
            # 主服务不可达/超时/租约关闭 → 全部静默回退本地兜底
            self.logger.info(f"【{self.service_name}-supervisor】租约不可用({e})，回退本地选卡")
            return None

    def _release_lease(self, confirm=False):
        """释放租约（幂等）。confirm=True：worker 就绪路径——租约转「确认占用」
        继续扣该卡额度（评审 20261221 第 1 项），由心跳 gpu_id=None / CONFIRM_TTL 解除；
        confirm=False：进程死亡路径（kill）——按 service_id 彻底清除租约与确认
        占用两类记录（二轮评审第 2 项：confirm 后 _lease_id 已清空，仅靠
        lease_id 释放不到 confirmed，必须按 service_id 才能闭环）。
        实现：urllib.request 走 http.client 纯 socket，不依赖事件循环，
        在 to_thread 工作线程中运行无问题（上轮第 2 项核实不成立），
        且本函数只被 to_thread 路径调用，不阻塞事件循环。
        九轮评审第 3 项：显式租约状态机（_lease_state）约束补发——
          held            持有 pending 租约（confirm/kill 均可发）
          confirm_pending confirm 已发出但响应未确认（允许补发 confirm 或
                          kill；迟到的旧 confirm 响应不改变状态）
          confirmed       已转确认占用（只允许 kill 补发）
          released        已彻底释放（吸收态——不再发任何请求）
        十轮评审第 2 项：状态写回绑定操作序号，迟到响应不倒退状态。
        十一轮评审第 2 项：序号门控被推翻——服务端成功释放是终态证据，
        不能因为「不是最新一次调用」而丢弃：
          a) kill1 成功但响应延迟，kill2 补发失败 → 若丢弃 kill1 的迟到
             成功响应，本地永远显示持有租约，而服务端早已释放；
          b) confirm 成功响应在途时 kill 先返回（released），迟到的
             confirmed 响应不能让状态离开 released。
        终态判定改为「身份匹配 + 终态吸收」（十二轮评审第 2 项收紧）：
          写回按**世代匹配**——响应携带的世代必须仍等于当前槽位世代才允许
          写新一代的状态。旧实例（gen1）的迟到响应在槽位已换代（gen2）时
          一律无操作：既不能把 gen2 污染成 confirmed/清 _lease_id（否则
          心跳看到"已确认"跳过补发，服务端却只有 gen1 的记录），也不能
          把 gen2 的 held 倒退成 released。
          released 的吸收语义只作用于**同一实例**：旧实例的 confirm 响应
          到达时若槽位已被 kill 置 released 且未换代，仍不得离开 released。
          kill 类成功响应（服务端已释放的终态证据）在世代匹配时无条件接受
          ——早先的成功释放依然证明服务端已释放。
        目标是"本地状态与服务端事实一致"，不是"保留旧值"或
        "只信最后一次网络调用"。"""
        with self._lease_lock:
            state = getattr(self, "_lease_state", "released")
            if state == "released":
                return   # 已彻底释放：迟到的调用（旧响应驱动）不再发出
            if confirm and state == "confirmed":
                return   # 已确认：重复 confirm 无意义（迟到响应驱动）
            lease_id = getattr(self, "_lease_id", None)
            lease_gen = getattr(self, "_lease_gen", None)
        import urllib.request, json as _json
        main_port = os.environ.get("MAIN_PORT", "8006")
        main_scheme = os.environ.get("MAIN_SCHEME", "https")
        url = (f"{main_scheme}://127.0.0.1:{main_port}/services/gpu/release")
        payload = (_json.dumps({"lease_id": lease_id,
                                "service_id": self.service_name,
                                "generation": lease_gen,
                                "confirm": confirm}).encode())
        # 发出前标记待确认（响应丢失时状态仍准确）
        with self._lease_lock:
            if getattr(self, "_lease_state", "released") == "released":
                return   # 锁窗口内有更新操作已彻底释放：本请求作废
            if confirm:
                self._lease_state = "confirm_pending"
        try:
            req = urllib.request.Request(url, data=payload,
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=2).read()
            # 成功：按语义迁移状态（世代匹配 + 同实例终态吸收）
            with self._lease_lock:
                cur_state = getattr(self, "_lease_state", "released")
                cur_gen = getattr(self, "_lease_gen", None)
                if confirm:
                    if cur_gen != lease_gen:
                        # 槽位已换代：旧实例的迟到响应对新一代状态无操作
                        return
                    if cur_state == "released":
                        # 同实例：released 是吸收态，不得离开
                        return
                    # held/confirm_pending/confirmed 且世代匹配 → 确认成功
                    self._lease_state = "confirmed"
                    self._lease_id = None   # confirm 后按 service_id 管理
                else:
                    if cur_gen != lease_gen and lease_gen is not None:
                        # 槽位已换代：旧实例的 kill 响应不碰新一代状态；
                        # 旧实例的服务端清理由 _unconfirmed_gens 补发兜底
                        return
                    # kill 类成功响应：服务端已释放 = 终态证据
                    self._lease_state = "released"
                    self._lease_id = None
                    self._lease_gen = None
                    self._ever_leased = False
        except Exception:
            # 失败：保留标识与状态 → 下次 kill/就绪路径按状态补发
            pass

    def _release_lease_killed(self):
        """kill 路径的清理请求：绑定被杀实例的冻结身份（十一轮第 1 项）。
        目标世代集合 = _unconfirmed_gens（kill 入口已挂账：本次被杀实例
        的世代 + 历史送达失败的世代）。集合**换代不清**（十二轮第 1 项：
        旧实例的服务端记录仍待清理，凭证不能被新租约接管抹掉），仅在
        对应世代的清理请求送达成功时移除。
        身份全部来自冻结快照，不读可变槽位——kill 在途期间新 worker
        可能已拿到新租约（_lease_gen 已是 gen2），读槽位会把新租约当成
        被杀实例的身份发出去。
        清理请求若彻底丢失，由心跳 gpu_id=None（带身份）/ TTL 兜底。"""
        with self._lease_lock:
            targets = sorted(self._unconfirmed_gens)
        if not targets:
            return   # 没有任何待清理的已知租约标识
        import urllib.request, json as _json
        main_port = os.environ.get("MAIN_PORT", "8006")
        main_scheme = os.environ.get("MAIN_SCHEME", "https")
        url = (f"{main_scheme}://127.0.0.1:{main_port}/services/gpu/release")
        for target_gen in targets:
            payload = (_json.dumps({"lease_id": None,
                                    "service_id": self.service_name,
                                    "generation": target_gen,
                                    "confirm": False}).encode())
            try:
                req = urllib.request.Request(url, data=payload,
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=2).read()
                # 该世代的清理已送达服务端：从挂账集合移除
                with self._lease_lock:
                    self._unconfirmed_gens.discard(target_gen)
            except Exception:
                # 送达失败：保留在 _unconfirmed_gens → 下次 kill 重试；
                # 服务端由心跳 gpu_id=None（带身份）/ TTL 兜底
                pass

    def spawn(self):
        """选卡 + 拉起 worker（模型仍在 worker 内懒加载，这里只起进程）。"""
        if self.alive():
            return
        gpu = self._pick_gpu()
        if gpu is None:
            free_desc = ""
            if _last_gpu_snapshot:
                free_desc = "，当前各卡空闲: " + ", ".join(
                    f"GPU{g} {m//1024}GB" for g, m in sorted(_last_gpu_snapshot.items()))
            raise RuntimeError(
                f"显存不足：没有 GPU 满足 {self.needed_mb//1024}GB 空闲{free_desc}。"
                f"请联系管理员释放 GPU 显存，或稍后重试")
        self.port = alloc_worker_port(self.service_name)
        env = dict(os.environ)
        # worker 只见选中卡：CUDA_VISIBLE_DEVICES 收窄为单卡，
        # gpu_picker 的 local_index 映射自动退化为单卡直通
        env["CUDA_VISIBLE_DEVICES"] = str(gpu)
        env["GPU_ID"] = str(gpu)
        env["GPU_CANDIDATES"] = str(gpu)
        env["WORKER_PORT"] = str(self.port)
        env.update(self.spawn_env_extra)
        env.setdefault("PYTHONUNBUFFERED", "1")
        log_dir = os.path.join(
            os.environ.get("PROJECT_ROOT",
                           os.path.dirname(os.path.dirname(os.path.dirname(
                               os.path.abspath(__file__))))),
            "logs", "services")
        os.makedirs(log_dir, exist_ok=True)
        log_fp = open(os.path.join(log_dir, f"{self.service_name}_worker.log"),
                      "a", buffering=1)
        self.proc = subprocess.Popen(
            [self.python_bin, self.script_path, "--worker"],
            env=env, stdout=log_fp, stderr=subprocess.STDOUT,
            start_new_session=True,
            # worker 脚本在 services/ 下，工作目录仍是项目根
            # （多数 worker 以相对路径定位 models/lib 等）
            cwd=os.path.dirname(os.path.dirname(self.script_path)) or None)
        self.gpu_id = str(gpu)
        self.last_used = time.time()
        self.logger.info(
            f"【{self.service_name}-supervisor】已拉起 worker "
            f"(PID: {self.proc.pid}, GPU: {gpu}, 端口: {self.port})")

    def wait_ready(self, timeout: float = WORKER_READY_TIMEOUT):
        """轮询 worker /health 就绪。worker 进程退出立即报错。"""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.proc is None or self.proc.poll() is not None:
                raise RuntimeError(
                    f"{self.service_name} worker 进程意外退出，"
                    f"详见 logs/services/{self.service_name}_worker.log")
            if self.ready():
                self.last_used = time.time()
                self.logger.info(
                    f"【{self.service_name}-supervisor】worker 就绪 "
                    f"| 冷启动耗时 {time.time()-t0:.0f}s")
                self._release_lease(confirm=True)  # P4：租约转确认占用（评审第1项）
                return
            time.sleep(2)
        raise RuntimeError(
            f"{self.service_name} worker 启动超时（{timeout:.0f}s），"
            f"详见 logs/services/{self.service_name}_worker.log")

    # ---- 卸载（杀进程树，上下文归零） ----

    def kill(self, reason: str):
        """杀掉 worker 进程树——空闲卸载/OOM 驱逐/停服的唯一卸载路径。
        十一轮评审第 1 项：入口在锁内固定被杀实例的租约身份
        （_killed_gen），model_unload 的回执用它——kill 在途期间 supervisor
        已为新 worker 拿到新租约（gen2）时，回执不能读可变的
        worker._lease_gen 槽位（会返回 gen2，路由层据此清掉刚建立的新租约）。"""
        with self._lease_lock:
            killed_gen = getattr(self, "_lease_gen", None)
            # 十二轮评审第 1 项：清理只看被杀实例的**已知租约标识**——
            # killed_gen 非 None 即清理（无论 held/confirm_pending/confirmed，
            # 服务端可能有 pending 或 confirmed 任一形态的记录）；
            # killed_gen 为 None 才是"本就无租约"，无需清理。
            # 换代不清 _unconfirmed_gens（旧凭证不能被新租约接管抹掉）。
            self._killed_gen = killed_gen
            # kill 即终态：本 worker 的租约无论释放请求成败都归本实例身份
            # 管理——_lease_state/_lease_gen 在此清位，新租约（若有）由
            # _try_lease_acquire 重新置位
            self._lease_state = "released"
            self._lease_id = None
            self._lease_gen = None
            if killed_gen is not None:
                # 本实例曾有租约 → 清理请求送达成功前挂账
                self._unconfirmed_gens.add(killed_gen)
        self._release_lease_killed()
        if not self.alive():
            self.proc = None
            return
        pid = self.proc.pid
        self.logger.info(f"【{self.service_name}-supervisor】正在卸载 worker"
                         f"（{reason}）| PID: {pid}")
        try:
            # start_new_session=True 使 worker 自成进程组，组杀干净
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:
            try:
                self.proc.terminate()
            except Exception:
                pass
        try:
            self.proc.wait(timeout=20)
        except Exception:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass
        self.proc = None
        self.gpu_id = None
        self.last_used = None
        self.logger.info(f"【{self.service_name}-supervisor】worker 已卸载，"
                         f"显存与 CUDA 上下文已彻底释放（{reason}）")

    # ---- 显存统计（worker 进程树，nvidia-smi 系统级视角） ----

    def tree_pids(self) -> list:
        pids = []
        if self.proc is not None:
            pids.append(self.proc.pid)
            try:
                import psutil
                pids.extend(c.pid for c in
                            psutil.Process(self.proc.pid).children(recursive=True))
            except Exception:
                pass
        return pids

    def vram_mb(self) -> int:
        """nvidia-smi 按进程树统计真实占用；worker 未跑返回 0。"""
        if not self.alive():
            return 0
        pids = self.tree_pids()
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-compute-apps=pid,used_memory",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5)
            total = 0
            for line in out.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) == 2:
                    try:
                        if int(parts[0]) in pids:
                            total += int(parts[1])
                    except ValueError:
                        continue
            return total
        except Exception:
            return 0


def _default_logger(service_name: str):
    import logging
    lg = logging.getLogger(f"{service_name}_supervisor")
    if not lg.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s"))
        lg.addHandler(h)
        lg.setLevel(logging.INFO)
    return lg


# ========== supervisor 侧 FastAPI 装配 ==========

def build_supervisor_app(worker: WorkerProc,
                         proxy_paths: list,
                         idle_timeout: int,
                         heartbeat_interval: int = 60,
                         guard_unload=None,
                         get_proxy_paths: list = None):
    """生成 supervisor 的 FastAPI app。

    proxy_paths: 业务端点列表（如 ["/generate", "/models"]），supervisor 全部
      透明转发到 worker（Form/JSON/文件字段透传）。
    guard_unload: 可选回调（如 sovits 训练中），返回 True 表示拒绝卸载。
    get_proxy_paths: GET 类业务端点（如 sovits 的 /models、/train/status），
      只转发不触发懒加载（worker 未跑返回 503）。
    """
    from fastapi import FastAPI, HTTPException, Request, Response
    from fastapi.responses import JSONResponse

    service_name = worker.service_name
    _main_service_url = None
    _load_lock = asyncio.Lock()
    # 在途请求计数：空闲卸载的「生成进行中」判据。
    # 旧实现用 _load_lock.locked() 判断，但 _proxy 的转发路径全程不持
    # _load_lock（ensure_loaded() 在进入转发前就释放了）——一个 90s 的生成
    # 正在跑、last_used 停在开始时刻，60s 后心跳循环会看到「空闲超时 + 锁
    # 空闲」→ 杀掉正在服务的 worker，请求 502。改用显式计数：
    # 转发进入 +1、finally -1，空闲卸载只在计数归零时执行。
    _inflight = 0

    # ---- 懒加载 ----

    async def ensure_loaded():
        async with _load_lock:
            _was_ready = worker.ready()
            if _was_ready:
                worker.last_used = time.time()
                return
            if worker.alive() and not worker.ready():
                # 已有 worker 在启动中，等它
                await asyncio.to_thread(worker.wait_ready)
            else:
                # 冷启动：选卡 + 拉起
                try:
                    await asyncio.to_thread(worker.spawn)
                    await asyncio.to_thread(worker.wait_ready)
                except RuntimeError as e:
                    raise HTTPException(503, str(e))
            # worker 从无到有：立即补发一次心跳。
            # 心跳周期 60s，若只等下一次定时心跳，设备管理页在 worker 就绪后
            # 最长一分钟仍显示「未加载」（注册表还是旧快照）。
            if not _was_ready:
                await asyncio.to_thread(_heartbeat)

    # ---- 心跳 ----

    def _heartbeat():
        loaded = worker.model_loaded()
        try:
            requests.post(
                f"{_main_service_url}/services/heartbeat",
                json={
                    "service_id": service_name,
                    "model_loaded": loaded,
                    "vram_used_mb": worker.vram_mb() if loaded else 0,
                    "last_used_time": worker.last_used,
                    "idle_timeout": idle_timeout,
                    "gpu_id": worker.gpu_id,  # 未加载时为 None：空闲服务不占任何卡
                    "host": "127.0.0.1",
                    "port": int(os.environ.get("SUPERVISOR_PORT", "0")),
                    # 七轮评审第3项：携带租约世代号，驱逐按实例身份精确清理。
                    # 十一轮评审第1项：worker 已被 kill 后 _lease_gen 槽位已清，
                    # 回退 kill 入口冻结的 _killed_gen——「该实例已死」的心跳
                    # 必须携带死者的身份才能做精确清理；新 worker 拿到新租约后
                    # _lease_gen 重新置位，优先生效
                    "generation": (getattr(worker, "_lease_gen", None)
                                   or getattr(worker, "_killed_gen", None)),
                },
                timeout=5, verify=False)
        except Exception as e:
            worker.logger.debug(f"【{service_name}-supervisor】心跳上报失败: {e}")

    # ---- 后台循环 ----

    # supervisor 自身空闲退出（按需启动，2026-12-18 统一集群管理 P5+）：
    # worker 被空闲卸载后，supervisor 本体再闲置 SUPERVISOR_IDLE_EXIT 秒
    # 就整体退出——闲时不再常驻（15 个 supervisor 各 ~620MB 共 9GB 的
    # Python 固定开销归零）。首个业务请求会由主服务
    # _check_subservice_health 自动拉起（start_server.sh start-<id>）。
    # 环境变量：SUPERVISOR_IDLE_EXIT=0/off/false 关闭（常驻，默认 300s）。
    # 评审 2567602 #663：旧实现对原始串直接 int()——设为 off/false 抛 ValueError
    # 导致 supervisor 启动崩溃，且 int 化后 off/false 判断成为死代码。
    # 先按字符串判定关闭开关，再数值解析并容错非法值。
    _raw_idle_exit = (os.environ.get("SUPERVISOR_IDLE_EXIT") or "300").strip().lower()
    if _raw_idle_exit in ("", "0", "off", "false", "no"):
        _supervisor_idle_exit = 0
    else:
        try:
            _supervisor_idle_exit = int(_raw_idle_exit)
        except ValueError:
            worker.logger.warning(
                f"【{service_name}-supervisor】SUPERVISOR_IDLE_EXIT="
                f"'{os.environ.get('SUPERVISOR_IDLE_EXIT')}' 非法，回退默认 300s")
            _supervisor_idle_exit = 300
    _worker_dead_since = None  # worker 被空闲卸载后的计时起点

    async def _background_loop():
        nonlocal _inflight, _worker_dead_since
        while True:
            await asyncio.sleep(heartbeat_interval)
            await asyncio.to_thread(_heartbeat)
            # 空闲卸载
            if (worker.alive() and worker.last_used is not None
                    and time.time() - worker.last_used > idle_timeout):
                if _inflight > 0:
                    worker.logger.info(
                        f"【{service_name}-supervisor】空闲卸载跳过："
                        f"{_inflight} 个请求在途")
                elif _load_lock.locked():
                    # 冷启动加载中（ensure_loaded 持锁期间）
                    worker.logger.info(
                        f"【{service_name}-supervisor】空闲卸载跳过：加载进行中")
                elif guard_unload and guard_unload():
                    worker.logger.info(
                        f"【{service_name}-supervisor】空闲卸载跳过：守卫拒绝"
                        f"（如训练进行中）")
                else:
                    await asyncio.to_thread(worker.kill, f"空闲超过 {idle_timeout}s")
                    _worker_dead_since = time.time()
            # supervisor 自身空闲退出：worker 已死 + 无在途请求 + 闲置达标
            # （_worker_dead_since 为 None 且 worker 不在 = 刚按需拉起还没人用过，
            #   从当下开始计闲置，无人使用同样退出）
            if (not worker.alive() and _worker_dead_since is None):
                _worker_dead_since = time.time()
            if (_supervisor_idle_exit > 0 and _worker_dead_since is not None
                    and not worker.alive() and _inflight == 0
                    and not _load_lock.locked()
                    and time.time() - _worker_dead_since > _supervisor_idle_exit):
                worker.logger.info(
                    f"【{service_name}-supervisor】supervisor 空闲 "
                    f"{_supervisor_idle_exit}s，按需模式退出（首个请求会自动拉起）")
                # 资源完整释放（按需模式退出，2026-12-18）：
                # 1) worker 组杀——os._exit 跳过 lifespan 清理段，必须在此显式杀，
                #    否则判定与退出之间恰好有请求进来 spawn 的 worker 会成孤儿占整卡
                #    （worker 自成进程组 start_new_session=True，kill 是组杀，CUDA 上下文随进程归零）
                # 2) 注册表注销（携带租约世代号——五轮评审第 2 项：
                #    unregister 精确清自己的世代，旧格式清理只删死记录，
                #    无世代号的活跃记录不会再被别的调用方误删）
                # 3) P4 租约归还（kill 内含 _release_lease，幂等）
                await asyncio.to_thread(worker.kill, "supervisor 按需模式退出")
                try:
                    requests.post(f"{_main_service_url}/services/unregister",
                                  json={"service_id": service_name,
                                        "generation": (getattr(worker, "_lease_gen", None)
                                                       or getattr(worker, "_killed_gen", None))},
                                  timeout=5, verify=False)
                except Exception:
                    pass
                # 4) 清掉自己的 PID 文件（start_service 写入；残留会误导人工排查，
                #    status/is_svc_running 用 kill -0 判定不受影响，自动拉起路径
                #    的 _cleanup_before_start 也会清——这里清是为日志干净）
                try:
                    _pid_file = os.path.join(
                        os.path.dirname(os.path.dirname(os.path.dirname(
                            os.path.abspath(__file__)))), "run",
                        f"{service_name}.pid")
                    if os.path.exists(_pid_file):
                        with open(_pid_file) as f:
                            if f.read().strip() == str(os.getpid()):
                                os.remove(_pid_file)
                except Exception:
                    pass
                os._exit(0)

    # ---- 转发 ----

    def _proxy(path: str):
        async def _handler(request: Request):
            nonlocal _inflight
            await ensure_loaded()
            _inflight += 1
            try:
                # 透传：Form 字段 / JSON / 文件，按原始 content-type 原样转发
                ctype = request.headers.get("content-type", "")
                if ctype.startswith("multipart/form-data"):
                    body = await request.body()
                    resp = await asyncio.to_thread(
                        requests.post,
                        f"http://127.0.0.1:{worker.port}{path}",
                        data=body,
                        headers={"Content-Type": ctype},
                        timeout=PROXY_TIMEOUT)
                else:
                    body = await request.body()
                    resp = await asyncio.to_thread(
                        requests.post,
                        f"http://127.0.0.1:{worker.port}{path}",
                        data=body,
                        headers={"Content-Type": ctype} if ctype else {},
                        timeout=PROXY_TIMEOUT)
            finally:
                _inflight -= 1
            if resp.status_code >= 400:
                try:
                    detail = resp.json().get("detail", resp.text[:300])
                except Exception:
                    detail = resp.text[:300]
                raise HTTPException(resp.status_code, detail)
            # 成功的业务请求刷新空闲计时（否则 last_used 停留在 spawn
            # 时间，空闲卸载会误杀刚服务完的 worker）
            worker.last_used = time.time()
            # 首个生成请求含模型加载，完成时 model_loaded 才真正翻转为 True；
            # 立即补发心跳让设备管理页跟上（不等最长 60s 的定时心跳）
            await asyncio.to_thread(_heartbeat)
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type"))
        return _handler

    # ---- supervisor 自有端点 ----

    async def health():
        return {"status": "ok",
                "worker_running": worker.alive(),
                "worker_ready": worker.ready(),
                "model_loaded": worker.model_loaded(),
                "gpu_id": worker.gpu_id,
                "last_used_time": worker.last_used,
                "idle_timeout": idle_timeout}

    async def model_load():
        await ensure_loaded()
        # 预加载语义不变：真正把权重载入显存须调 worker 的 /model/load
        # （worker 内懒加载，supervisor 的 spawn 只起进程）
        try:
            resp = await asyncio.to_thread(
                requests.post,
                f"http://127.0.0.1:{worker.port}/model/load", timeout=PROXY_TIMEOUT)
            if resp.status_code >= 400:
                raise HTTPException(resp.status_code, resp.text[:300])
            return resp.json()
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(500, f"worker 预加载失败: {e}")

    async def model_unload():
        """OOM 驱逐链路：真实卸载（杀 worker 进程树，释放整卡）。
        十轮评审第 1 项：返回被杀 worker 的租约世代号——被驱逐实例自己的
        (实例, 租约)标识，主服务据它精确清理。
        十一轮评审第 1 项：回执读 kill 入口固定的 _killed_gen（不可变快照），
        不读 worker._lease_gen 槽位——kill 在途期间新 worker 可能已拿到新
        租约（槽位已是 gen2），读槽位会让路由层清掉刚建立的新租约。"""
        if not worker.alive():
            return {"success": True, "detail": "worker 本就未加载",
                    "generation": None}   # 未加载 = 本次没杀任何实例
        receipt_gen = None
        async with _load_lock:
            if worker.alive():
                if guard_unload and guard_unload():
                    raise HTTPException(400, f"{service_name} 卸载被拒绝"
                                           f"（训练/推理进行中）")
                await asyncio.to_thread(worker.kill, "OOM 驱逐/手动卸载")
                # 回执在锁内捕获（kill 返回时已冻结）——锁释放后新请求可能
                # 立刻 spawn 新 worker 拿到新租约（清掉 _killed_gen），
                # 锁外再读会丢失回执
                receipt_gen = getattr(worker, "_killed_gen", None)
        return {"success": True, "detail": "worker 已卸载，整卡释放",
                "generation": receipt_gen}

    async def model_status():
        loaded = worker.model_loaded()
        return {"model_loaded": loaded,
                "vram_mb": worker.vram_mb() if loaded else 0,
                "gpu_id": worker.gpu_id,
                "worker_pid": worker.proc.pid if worker.alive() else None,
                "idle_timeout": idle_timeout}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal _main_service_url
        global _hb_task
        main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
        main_port = os.environ.get("MAIN_PORT", "8006")
        main_scheme = os.environ.get("MAIN_SCHEME", "https")
        _main_service_url = f"{main_scheme}://{main_host}:{main_port}"
        # 注册（心跳自带自动注册，这里只是让注册尽早发生）
        for attempt in range(3):
            try:
                requests.post(
                    f"{_main_service_url}/services/register",
                    json={"service_id": service_name,
                          "port": int(os.environ.get("SUPERVISOR_PORT", "0")),
                          "host": "127.0.0.1",
                          "gpu_id": None},  # supervisor 不占卡；worker 拉起后由心跳上报真实卡号
                    timeout=5, verify=False)
                break
            except Exception:
                await asyncio.sleep(2)
        # PRELOAD_<NAME>=1：启动期预热（spawn worker + 载入权重）。
        # start_server.sh 导出 PRELOAD_* 并据此决定等待时长（START_WAIT_PRELOAD=180s）；
        # 若这里不实现，脚本会白等 180s 而 supervisor 的 /health 秒回，
        # 用户以为已预热、首次请求仍吃冷启动。
        # 变量名约定：PRELOAD_<大写服务名>（如 PRELOAD_VOXCPM）。
        # 历史包袱：脚本对 pilottts 服务导出的是 PRELOAD_PILOTTS（单 T，
        # 与服务名 pilottts 不匹配），做别名兼容而非强推改名。
        _preload_name = f"PRELOAD_{service_name.upper()}"
        _preload_aliases = {_preload_name}
        if service_name.upper() == "PILOTTTS":
            _preload_aliases.add("PRELOAD_PILOTTS")
        _preload_on = any(os.environ.get(a) == "1" for a in _preload_aliases)
        if _preload_on:
            worker.logger.info(
                f"【{service_name}-supervisor】{_preload_name}=1，"
                f"启动期预热（spawn worker + 载入权重）...")
            try:
                await asyncio.to_thread(worker.spawn)
                await asyncio.to_thread(worker.wait_ready)
                # worker app 已起；权重载入走 worker 的 /model/load
                resp = await asyncio.to_thread(
                    requests.post,
                    f"http://127.0.0.1:{worker.port}/model/load",
                    timeout=PROXY_TIMEOUT)
                if resp.status_code == 200:
                    worker.logger.info(
                        f"【{service_name}-supervisor】预热完成（权重已载入）")
                else:
                    worker.logger.warning(
                        f"【{service_name}-supervisor】预热 /model/load 返回 "
                        f"HTTP {resp.status_code}: {resp.text[:200]}")
                await asyncio.to_thread(_heartbeat)
            except Exception as e:
                # 预热失败不阻断 supervisor 启动：懒加载路径仍在，
                # 首个业务请求会重新拉起 worker
                worker.logger.warning(
                    f"【{service_name}-supervisor】启动期预热失败"
                    f"（回退懒加载）: {e}")
        _hb_task = asyncio.create_task(_background_loop())
        yield
        _hb_task.cancel()
        if worker.alive():
            await asyncio.to_thread(worker.kill, "supervisor 停止")
        try:
            requests.post(f"{_main_service_url}/services/unregister",
                          json={"service_id": service_name},
                          timeout=5, verify=False)
        except Exception:
            pass

    app = FastAPI(title=f"{service_name} supervisor", lifespan=lifespan)
    app.get("/health")(health)
    app.get("/model/status")(model_status)
    app.post("/model/load")(model_load)
    app.post("/model/unload")(model_unload)
    for p in proxy_paths:
        app.post(p)(_proxy(p))

    # GET 类业务端点（如 sovits 的 /models、/train/status、/train/datasets）：
    # worker 未跑时返回 503（懒加载只挂在业务写操作上，避免空查询拉起 worker）
    def _proxy_get(path: str):
        async def _handler():
            if not worker.alive():
                raise HTTPException(503, f"{service_name} worker 未运行")
            resp = await asyncio.to_thread(
                requests.get, f"http://127.0.0.1:{worker.port}{path}", timeout=60)
            return Response(content=resp.content, status_code=resp.status_code,
                            media_type=resp.headers.get("content-type"))
        return _handler

    for p in (get_proxy_paths or []):
        app.get(p)(_proxy_get(p))

    return app
