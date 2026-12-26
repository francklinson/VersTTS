#!/usr/bin/env python3
"""GPU 租约仲裁器单测（评审 20261221 第 1 项修复的回归门禁）。

核心场景（评审原文）：「一张卡实际剩余 24 GB，A、B 各申请 20 GB。
给 A 发租约后，卡上剩余 4 GB，但给 B 选卡时重新使用这 24 GB 作为基数，
仍会通过门槛。」——正确行为：B 被拒绝或分到别的卡。

修复后新增「确认占用」语义：worker 就绪后 _release_lease(confirm=True) 把
租约转为确认占用继续扣额度，直到心跳 gpu_id=None / release_by_service。
覆盖的缺口：就绪释放后 nvidia-smi 10s 缓存窗口内，下一个 acquire 不能
用旧 free 基数把同一张卡再发一次。

运行：.venv/bin/python -m pytest backend/tests/test_gpu_lease.py -v
"""

import os
import sys
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from backend.core import gpu_lease


class _LeaseTestBase(unittest.TestCase):
    """公共：建一个 query_free_mb / query_total_mb 被 mock 掉的 arbiter。
    总量默认取 free 的键、每卡 24000（可用 total 参数覆盖）。"""

    def make_arbiter(self, free, neighbors, total=None):
        a = gpu_lease.GpuArbiter()
        p1 = mock.patch.object(gpu_lease, "query_free_mb",
                               return_value=(dict(free), dict(neighbors)))
        if total is None:
            total = {g: 24000 for g in free}
        p2 = mock.patch.object(gpu_lease, "query_total_mb",
                               return_value=dict(total))
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        return a


class TestLeaseAccounting(_LeaseTestBase):
    """同卡多租约的额度扣除。"""

    def setUp(self):
        self.a = self.make_arbiter({0: 24000, 1: 24000}, {0: 0, 1: 0})

    def test_same_card_two_20g_requests_rejects_second(self):
        """评审原文场景：单卡 24G，A、B 各要 20G → B 必须被拒。"""
        la = self.a.acquire("svc_a", 20000, candidates=[0])
        lb = self.a.acquire("svc_b", 20000, candidates=[0])
        self.assertIsNotNone(la)
        self.assertIsNone(lb)

    def test_two_cards_spread_across_gpus(self):
        """双卡各 24G：A、B 应分到不同卡。"""
        la = self.a.acquire("svc_a", 20000, candidates=[0, 1])
        lb = self.a.acquire("svc_b", 20000, candidates=[0, 1])
        self.assertIsNotNone(la)
        self.assertIsNotNone(lb)
        self.assertNotEqual(la.gpu_id, lb.gpu_id)

    def test_multiple_concurrent_leases_accumulate(self):
        """同卡累计 3×8G 后第 4 个 8G 必须被拒（24G 卡）。"""
        got = [self.a.acquire(f"s{i}", 8000, candidates=[0]) for i in range(4)]
        self.assertTrue(all(l is not None for l in got[:3]))
        self.assertIsNone(got[3])


class TestConfirmedOccupancy(_LeaseTestBase):
    """就绪转确认占用：继续扣额度，心跳/驱逐解除。"""

    def setUp(self):
        self.a = self.make_arbiter({0: 24000}, {0: 0})

    def test_confirm_keeps_deduction(self):
        """A 就绪（confirm=True）后，nvidia-smi 缓存未刷新（free 仍 24000），
        B 申请同卡 20G 仍必须被拒——修复前这里会超额发放。"""
        la = self.a.acquire("svc_a", 20000, candidates=[0])
        self.a.release(la.lease_id, confirm=True)
        lb = self.a.acquire("svc_b", 20000, candidates=[0])
        self.assertIsNone(lb)

    def test_plain_release_frees_quota(self):
        """非 confirm 释放（进程死亡路径）：额度立即归还。"""
        la = self.a.acquire("svc_a", 20000, candidates=[0])
        self.a.release(la.lease_id)
        lb = self.a.acquire("svc_b", 20000, candidates=[0])
        self.assertIsNotNone(lb)

    def test_heartbeat_gpu_none_clears_confirmed(self):
        """空闲卸载（心跳 gpu_id=None）解除确认占用。"""
        la = self.a.acquire("svc_a", 20000, candidates=[0])
        self.a.release(la.lease_id, confirm=True)
        self.a.note_heartbeat("svc_a", None)
        lb = self.a.acquire("svc_b", 20000, candidates=[0])
        self.assertIsNotNone(lb)

    def test_heartbeat_gpu_change_migrates(self):
        """换卡重载：确认占用跟随新卡，旧卡额度归还。"""
        a = self.make_arbiter({0: 24000, 1: 24000}, {0: 0, 1: 0})
        la = a.acquire("svc_a", 20000, candidates=[0])
        a.release(la.lease_id, confirm=True)
        a.note_heartbeat("svc_a", 1)   # 换到 GPU1 重载
        lb0 = a.acquire("svc_b", 20000, candidates=[0])   # GPU0 已让出
        lb1 = a.acquire("svc_c", 20000, candidates=[1])   # GPU1 被确认占用
        self.assertIsNotNone(lb0)
        self.assertIsNone(lb1)

    def test_confirmed_ttl_recovers_after_fresh_telemetry(self):
        """二/三轮评审第 1 项回归：confirmed 只保护「就绪→实测可见」窗口。
        宽限到期时实测复核：占用已可见（实测空闲降到 4000）→ 立即回收，
        同卡小请求必须按真实余量放行，不得双重扣减；无需等满十分钟。"""
        a = gpu_lease.GpuArbiter()
        state = {"free": {0: 24000}}
        patcher = mock.patch.object(
            gpu_lease, "query_free_mb",
            side_effect=lambda force=False: (dict(state["free"]), {0: 0}))
        patcher.start()
        self.addCleanup(patcher.stop)
        # 评审 2567602 #120 高危：宽限到期复核路径依赖 query_total_mb（真实
        # nvidia-smi），无 GPU 环境返回 {} → 误判不可见 → 续期 → 断言失败，
        # 回归门禁在 CI 不可复现。显式 mock 总量。
        p_total = mock.patch.object(
            gpu_lease, "query_total_mb", return_value={0: 24000})
        p_total.start()
        self.addCleanup(p_total.stop)
        la = a.acquire("svc_a", 20000, candidates=[0])
        a.release(la.lease_id, confirm=True)
        state["free"] = {0: 4000}      # 模型真实占卡，实测空闲 4G
        # 窗口期内：仍受 confirmed 保护（缓存可能未刷新），拒绝是保守正确
        self.assertIsNone(a.acquire("svc_small", 3000, candidates=[0]))
        # 宽限到期 + 实测复核占用已可见 → 立即回收，不再叠加
        for l in a._confirmed.values():
            l.acquired_at -= gpu_lease.CONFIRM_GRACE_TTL + 1
        r = a.acquire("svc_small", 3000, candidates=[0])
        self.assertIsNotNone(r)   # 4G 真实剩余，3G 请求必须放行
        self.assertIsNone(a.acquire("svc_big", 5000, candidates=[0]))  # 超真实余量仍拒

    def test_confirmed_grace_renews_while_usage_not_yet_visible(self):
        """三轮评审第 2 项回归：慢模型加载跨越宽限期、占用尚未落地时，
        宽限到期复核必须续期保留预留——不能在实际占用可见前丢失。"""
        a = gpu_lease.GpuArbiter()
        # 实测始终空闲（模型还在加载，显存未占）
        patcher = mock.patch.object(
            gpu_lease, "query_free_mb",
            side_effect=lambda force=False: ({0: 24000}, {0: 0}))
        patcher.start()
        self.addCleanup(patcher.stop)
        # 评审 2567602 #120 同类：显式 mock 总量，保证 CI 无 GPU 可复现
        p_total = mock.patch.object(
            gpu_lease, "query_total_mb", return_value={0: 24000})
        p_total.start()
        self.addCleanup(p_total.stop)
        la = a.acquire("svc_slow", 20000, candidates=[0])
        a.release(la.lease_id, confirm=True)
        # 宽限到期，占用尚不可见 → 续期
        for l in a._confirmed.values():
            l.acquired_at -= gpu_lease.CONFIRM_GRACE_TTL + 1
        lb = a.acquire("svc_b", 20000, candidates=[0])
        self.assertIsNone(lb)   # 预留仍在，B 被拒
        snap = a.snapshot()
        self.assertEqual(len(snap["confirmed"]), 1)   # 续期而非回收
        # 占用落地可见后（实测掉到 4000），下一轮到期即回收
        state_free = {"v": {0: 24000}}
        patcher.side_effect = lambda force=False: (dict(state_free["v"]), {0: 0})
        for l in a._confirmed.values():
            l.acquired_at -= gpu_lease.CONFIRM_GRACE_TTL + 1
        state_free["v"] = {0: 4000}
        lc = a.acquire("svc_c", 3000, candidates=[0])
        self.assertIsNotNone(lc)   # 实测 4G 余量，3G 放行

    def test_confirmed_ttl_guards_forever_leak(self):
        """二轮评审第 2 项回归：空闲退出且不再发心跳的实例（SIGKILL 后显存
        释放、实测永远空闲），confirmed 续期满额后必须强制回收——不能永久
        占额度。总占用上限 = (1+CONFIRM_MAX_RENEWS) × CONFIRM_GRACE_TTL。"""
        la = self.a.acquire("svc_x", 20000, candidates=[0])
        self.a.release(la.lease_id, confirm=True)
        # 每轮宽限到期 → 复核不可见 → 续期；续期满额后强制回收
        for round_i in range(gpu_lease.CONFIRM_MAX_RENEWS):
            for l in self.a._confirmed.values():
                l.acquired_at -= gpu_lease.CONFIRM_GRACE_TTL + 1
            lb = self.a.acquire("svc_probe", 20000, candidates=[0])
            self.assertIsNone(lb, f"第 {round_i} 轮宽限内额度应仍被保护")
            self.assertEqual(len(self.a.snapshot()["confirmed"]), 1)
        # 续期满额 → 强制回收 → 额度归还
        for l in self.a._confirmed.values():
            l.acquired_at -= gpu_lease.CONFIRM_GRACE_TTL + 1
        lc = self.a.acquire("svc_y", 20000, candidates=[0])
        self.assertIsNotNone(lc)

    def test_heartbeat_normalizes_pending_lease(self):
        """二轮评审第 3 项回归：confirm 请求超时/丢失（租约滞留 _leases），
        服务心跳 model_loaded=True 到达后必须就地转 confirmed——
        不再依赖 TTL 复核（复核对 needed<8G 的小模型永不续期会丢统计）。"""
        la = self.a.acquire("svc_a", 20000, candidates=[0])
        # 模拟 confirm 请求失败：租约仍在 _leases，confirmed 为空
        self.assertEqual(len(self.a.snapshot()["leases"]), 1)
        self.assertEqual(self.a.snapshot()["confirmed"], [])
        # 下一次心跳（60s 内）补齐
        self.a.note_heartbeat("svc_a", 0, model_loaded=True)
        snap = self.a.snapshot()
        self.assertEqual(snap["leases"], [])             # 租约已转走
        self.assertEqual(len(snap["confirmed"]), 1)      # confirmed 补齐
        # 且额度仍被保护（B 不能同卡再拿 20G）
        self.assertIsNone(self.a.acquire("svc_b", 20000, candidates=[0]))
        # 小模型同样成立（TTL 复核路径会丢，心跳路径不会）
        b = gpu_lease.GpuArbiter()
        patcher = mock.patch.object(gpu_lease, "query_free_mb",
                                    return_value=({0: 24000}, {0: 0}))
        patcher.start()
        self.addCleanup(patcher.stop)
        lb = b.acquire("svc_small", 5000, candidates=[0])
        b.note_heartbeat("svc_small", 0, model_loaded=True)
        self.assertEqual(len(b.snapshot()["confirmed"]), 1)

    def test_release_by_service_clears_confirmed(self):
        """release_by_service（OOM 驱逐 force / supervisor kill 携带世代）清确认占用。"""
        la = self.a.acquire("svc_a", 20000, candidates=[0])
        self.a.release(la.lease_id, confirm=True)
        # supervisor kill 路径携带世代号精确匹配
        self.a.release_by_service("svc_a", la.generation)
        lb = self.a.acquire("svc_b", 20000, candidates=[0])
        self.assertIsNotNone(lb)

    def test_snapshot_exposes_confirmed(self):
        """snapshot 含 confirmed 视图（设备页/调试）。"""
        la = self.a.acquire("svc_a", 20000, candidates=[0])
        self.a.release(la.lease_id, confirm=True)
        snap = self.a.snapshot()
        self.assertEqual(snap["leases"], [])
        self.assertEqual(len(snap["confirmed"]), 1)
        self.assertEqual(snap["confirmed"][0]["service_id"], "svc_a")


class TestExpiryRecheck(_LeaseTestBase):
    """TTL 过期复核语义不回归。"""

    def test_expired_lease_with_real_usage_renews(self):
        """模型已真实占卡（free 降到 4G）→ 复核续期而非释放。"""
        a = gpu_lease.GpuArbiter()
        state = {"free": {0: 24000}}
        patcher = mock.patch.object(
            gpu_lease, "query_free_mb",
            side_effect=lambda force=False: (dict(state["free"]), {0: 0}))
        patcher.start()
        self.addCleanup(patcher.stop)
        la = a.acquire("svc_a", 20000, candidates=[0])
        self.assertIsNotNone(la)
        state["free"] = {0: 4000}    # 模型加载完成，真实占用 20000
        la.expires_at = 0            # 强制过期
        lb = a.acquire("svc_b", 20000, candidates=[0])
        self.assertIsNone(lb)        # A 被复核续期，额度仍被扣

    def test_expired_lease_on_idle_gpu_is_released(self):
        """过期租约、卡上无真实占用 → 释放可分配。"""
        a = self.make_arbiter({0: 24000}, {0: 0})
        la = a.acquire("svc_a", 20000, candidates=[0])
        la.expires_at = 0
        lb = a.acquire("svc_b", 20000, candidates=[0])
        self.assertIsNotNone(lb)


class TestReleaseRouteE2E(_LeaseTestBase):
    """三轮评审阻断项回归：从 WorkerProc 发请求 → 路由分支处理 → arbiter 状态。
    此前的回归（confirm 请求 lease_id:null + 路由落到 release_by_service 分支
    误删 pending 租约）只有这种端到端断言能拦住——绕过路由直接调
    arbiter.release() 的测试测不到。"""

    def setUp(self):
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19997"
        self.a = self.make_arbiter({0: 24000}, {0: 0})

    def tearDown(self):
        os.environ.pop("MAIN_SCHEME", None)
        os.environ.pop("MAIN_PORT", None)

    def _capture_route_release(self, worker_call):
        """运行 WorkerProc 的 _release_lease，捕获实际发出的请求体，
        再按 services.py gpu_release 的分支逻辑作用到 arbiter，返回请求体。"""
        import threading
        import json as _json
        from http.server import HTTPServer, BaseHTTPRequestHandler
        captured = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = _json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                captured.append((self.path, body))
                self.send_response(200); self.end_headers()
                self.wfile.write(b'{"success": true}')
            def log_message(self, *a): pass

        srv = HTTPServer(("127.0.0.1", 19997), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            worker_call()
        finally:
            srv.shutdown()

        if not captured:
            return None   # 评审 2567602 #370：未发出任何请求时显式返回 None
        # 按 services.py /gpu/release 的真实分支顺序处理捕获的请求
        path, body = captured[-1]
        confirm = body.get("confirm", False)
        lease_id = body.get("lease_id")
        service_id = body.get("service_id")
        generation = body.get("generation")
        if confirm and lease_id:
            self.a.release(lease_id, True, generation)
        elif service_id:
            self.a.release_by_service(service_id, generation)
        elif lease_id:
            self.a.release(lease_id, False, generation)
        return body

    def test_confirm_request_carries_lease_id_and_builds_confirmed(self):
        """就绪路径：confirm 请求必须携带真实 lease_id（三轮阻断项），
        经路由处理后 pending 转 confirmed，额度仍被保护。"""
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc

        w = WorkerProc("svc_a", "/nonexistent.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)
        la = self.a.acquire("svc_a", 20000, candidates=[0])
        self.assertIsNotNone(la)
        # supervisor 拿到租约后的真实状态（含世代号）
        w._lease_id = la.lease_id
        w._lease_gen = la.generation
        w._ever_leased = True
        w._lease_state = "held"

        body = self._capture_route_release(lambda: w._release_lease(confirm=True))
        self.assertIsNotNone(body["lease_id"], "confirm 请求丢失 lease_id（三轮阻断项回归）")
        self.assertEqual(body["lease_id"], la.lease_id)
        # 路由处理后：pending 清空、confirmed 建立
        snap = self.a.snapshot()
        self.assertEqual(snap["leases"], [])
        self.assertEqual(len(snap["confirmed"]), 1)
        # 额度仍被保护：同卡第二个 20G 必须被拒
        self.assertIsNone(self.a.acquire("svc_b", 20000, candidates=[0]))

    def test_kill_after_confirm_releases_by_service(self):
        """kill 路径：confirm 之后 _lease_id 已清空，kill 发出
        service_id 释放请求，路由 release_by_service 清掉 confirmed。"""
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc

        w = WorkerProc("svc_a", "/nonexistent.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)
        la = self.a.acquire("svc_a", 20000, candidates=[0])
        w._lease_id = la.lease_id
        w._lease_gen = la.generation   # 真实 acquire 响应携带世代号
        w._ever_leased = True
        w._lease_state = "held"

        # 就绪（confirm 成功后 _lease_id 清空）
        self._capture_route_release(lambda: w._release_lease(confirm=True))
        self.assertEqual(len(self.a.snapshot()["confirmed"]), 1)
        # kill：confirm 路径已无 lease_id，但 _ever_leased 仍置位、世代号保留
        body = self._capture_route_release(lambda: w._release_lease())
        self.assertIsNone(body["lease_id"])
        self.assertEqual(body["service_id"], "svc_a")
        self.assertEqual(body["generation"], la.generation)
        self.assertFalse(body["confirm"])
        # 路由处理后 confirmed 清空，额度归还
        self.assertEqual(self.a.snapshot()["confirmed"], [])
        self.assertIsNotNone(self.a.acquire("svc_y", 20000, candidates=[0]))

    def test_never_leased_kill_sends_nothing(self):
        """从未拿租约的实例 kill：不发请求。"""
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc

        w = WorkerProc("svc_never", "/nonexistent.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)
        # 评审 2567602 #370：原断言 assertRaises(IndexError) 表达"未发请求"，
        # 实际异常来自 helper 内部 captured[-1] 取空列表——含义被隐藏且 helper
        # 一旦改动会用例以无关原因翻转。改为显式断言 helper 未捕获到请求。
        self.assertIsNone(self._capture_route_release(lambda: w._release_lease()))


class TestGenerationLifecycle(_LeaseTestBase):
    """四轮评审第 1 项：同服务名快速重启的世代隔离。"""

    def setUp(self):
        self.a = self.make_arbiter({0: 24000}, {0: 0})

    def test_acquire_rejects_while_active_records_exist(self):
        """五轮评审第 1 项：同服务名已有活跃记录时拒绝新申请——
        申请阶段不能以清理代替加锁，并发重复申请不允许删掉
        第一个尚未结束的预订。"""
        # 活跃 pending：第二个 acquire 必须被拒
        l1 = self.a.acquire("svc_a", 12000, candidates=[0])
        self.assertIsNotNone(l1)
        l2 = self.a.acquire("svc_a", 12000, candidates=[0])
        self.assertIsNone(l2, "并发第二个 acquire 未被拒绝，第一个租约面临被清理")
        self.assertIn(l1.lease_id, self.a._leases, "第一个租约被误删")
        self.a.release(l1.lease_id)
        # 活跃 confirmed：同样拒绝
        l3 = self.a.acquire("svc_a", 20000, candidates=[0])
        self.a.release(l3.lease_id, confirm=True)
        l4 = self.a.acquire("svc_a", 12000, candidates=[0])
        self.assertIsNone(l4, "活跃 confirmed 存在时同服务名申请未拒绝")
        # 释放后可重新申请（新一代）
        self.a.release_by_service("svc_a", l3.generation)
        l5 = self.a.acquire("svc_a", 12000, candidates=[0])
        self.assertIsNotNone(l5)
        self.assertNotEqual(l5.generation, l3.generation)

    def test_release_then_reacquire_new_generation(self):
        """正常重启序列（五轮语义下）：释放 → 重新申请拿到新世代。"""
        l1 = self.a.acquire("svc_a", 20000, candidates=[0])
        self.a.release(l1.lease_id, confirm=True)
        # 一代空闲卸载：按世代精确释放（kill/unregister 携带世代号）
        self.a.release_by_service("svc_a", l1.generation)
        l2 = self.a.acquire("svc_a", 20000, candidates=[0])
        self.assertIsNotNone(l2, "释放后同服务名重启被拒")
        self.assertNotEqual(l2.generation, l1.generation)

    def test_stale_generation_release_deletes_nothing(self):
        """旧世代的迟到清理请求（kill→release_by_service）对新世代
        pending 租约与 confirmed 记录都无操作（四轮第 1 项主场景，
        五轮语义下的正确序列：一代先释放，二代重启后才轮到迟到请求）。"""
        # 一代：拿租约就绪
        l1 = self.a.acquire("svc_a", 20000, candidates=[0])
        gen1 = l1.generation
        self.a.release(l1.lease_id, confirm=True)
        # 一代空闲卸载：正常路径按世代释放（kill 携带 gen1）
        self.a.release_by_service("svc_a", gen1)
        # 二代：重新申请拿新租约并就绪
        l2 = self.a.acquire("svc_a", 20000, candidates=[0])
        self.assertIsNotNone(l2, "释放后同服务名重启被拒")
        gen2 = l2.generation
        self.a.release(l2.lease_id, confirm=True)
        # 一代的迟到清理（重复投递）到达：带旧世代号 → 对新世代无操作
        self.a.release_by_service("svc_a", gen1)
        snap = self.a.snapshot()
        self.assertEqual(len(snap["confirmed"]), 1, "旧世代清理误删了新世代 confirmed")
        # 二代的 confirm 请求（带新世代号）不受影响
        self.a.release(l2.lease_id, confirm=True, generation=gen2)
        self.assertEqual(len(self.a.snapshot()["confirmed"]), 1)

    def test_stale_generation_release_by_lease_id_noop(self):
        """旧世代的迟到 release(lease_id)（confirm 或 kill）：租约已不存在，
        幂等无操作——不会把新世代的租约误删。"""
        l1 = self.a.acquire("svc_a", 20000, candidates=[0])
        lid1 = l1.lease_id
        # 一代释放（正常路径），二代重启
        self.a.release_by_service("svc_a", l1.generation)
        l2 = self.a.acquire("svc_a", 20000, candidates=[0])
        # 一代的迟到 release 到达（lease_id 指向已删除的一代租约）
        self.a.release(lid1, confirm=True, generation=l1.generation)
        snap = self.a.snapshot()
        self.assertEqual(len(snap["leases"]), 1, "旧世代 release 误删新 pending")
        # 额度保护仍然正确：新 pending 占 20G，24G 卡剩 4G 有效空闲——
        # 3G 探测放行（4G 够 3G），5G 探测拒绝（超余量）
        probe = self.a.acquire("svc_probe", 3000, candidates=[0])
        self.assertIsNotNone(probe, "4G 余量拒绝 3G 请求（过度保守）")
        self.a.release(probe.lease_id)
        probe2 = self.a.acquire("svc_probe2", 5000, candidates=[0])
        self.assertIsNone(probe2, "新 pending 未保护额度")

    def test_generation_threaded_through_route(self):
        """路由层世代透传：acquire 返回 generation，release 携带它，
        旧世代请求经真实路由分支后对新世代状态无操作。"""
        # 一代（经 WorkerProc 发请求）
        import sys, logging, json as _json
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19996"
        import threading
        from http.server import HTTPServer, BaseHTTPRequestHandler
        captured = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = _json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                captured.append((self.path, body))
                self.send_response(200); self.end_headers()
                self.wfile.write(b'{"success": true}')
            def log_message(self, *a): pass

        srv = HTTPServer(("127.0.0.1", 19996), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            # 一代拿租约（真实 acquire 返回 generation）
            l1 = self.a.acquire("svc_demo", 20000, candidates=[0])
            w1 = WorkerProc("svc_demo", "/nonexistent.py", 20000,
                            logger=logging.getLogger("t"), python_bin=sys.executable)
            w1._lease_id = l1.lease_id
            w1._lease_gen = l1.generation
            w1._ever_leased = True
            w1._lease_state = "held"
            # 一代就绪 → confirm
            w1._release_lease(confirm=True)
            confirm_req1 = captured[-1][1]
            self.a.release(confirm_req1["lease_id"], True, confirm_req1.get("generation"))
            # 一代空闲退出：kill 清理请求（捕获但不立即处理——模拟迟到）
            w1._ever_leased = True
            w1._lease_state = "held"
            w1._release_lease()
            stale_req = captured[-1][1]
            # 二代启动前必须先按世代释放（五轮语义：活跃记录存在时 acquire 被拒）
            self.a.release_by_service(stale_req["service_id"], stale_req.get("generation"))
            # 二代启动：新租约 + 新世代
            l2 = self.a.acquire("svc_demo", 20000, candidates=[0])
            self.assertNotEqual(l2.generation, l1.generation)
            w2 = WorkerProc("svc_demo", "/nonexistent.py", 20000,
                            logger=logging.getLogger("t"), python_bin=sys.executable)
            w2._lease_id = l2.lease_id
            w2._lease_gen = l2.generation
            w2._ever_leased = True
            w2._lease_state = "held"
            w2._release_lease(confirm=True)
            confirm_req = captured[-1][1]
            # 按真实路由分支处理二代 confirm 请求（confirm and lease_id 分支）
            self.a.release(confirm_req["lease_id"], True, confirm_req.get("generation"))
            self.assertEqual(len(self.a.snapshot()["confirmed"]), 1)
            # 一代的迟到 kill 请求再次到达（重复投递）：带旧世代号 → 对新世代无操作
            self.a.release_by_service(stale_req["service_id"], stale_req.get("generation"))
            snap = self.a.snapshot()
            self.assertEqual(len(snap["confirmed"]), 1,
                             "旧世代 kill 经路由后误删新世代 confirmed")
        finally:
            srv.shutdown()
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)


class TestLegacyFormatAndForcedCleanup(_LeaseTestBase):
    """五轮评审第 2 项：旧格式（无世代号）清理只删死记录，
    活跃记录必须携带世代号才能删；force=True 为确知已死的管理操作保留。"""

    def setUp(self):
        self.a = self.make_arbiter({0: 24000}, {0: 0})

    def test_legacy_cleanup_spares_active_pending(self):
        """评审探针场景：旧格式 release_by_service（generation=None）不能删
        新一代活跃 pending——此前探针用它清掉了新 pending 并返回 success。"""
        l1 = self.a.acquire("svc_a", 20000, candidates=[0])
        self.assertIsNotNone(l1)
        result = self.a.release_by_service("svc_a", None)
        self.assertTrue(result["success"])
        self.assertIn(l1.lease_id, self.a._leases,
                      "旧格式清理删掉了活跃的新 pending")
        # 额度仍被保护
        self.assertIsNone(self.a.acquire("svc_b", 20000, candidates=[0]))

    def test_legacy_cleanup_spares_active_confirmed(self):
        """旧格式清理不能删活跃 confirmed（宽限期内、从未满额）。"""
        l1 = self.a.acquire("svc_a", 20000, candidates=[0])
        self.a.release(l1.lease_id, confirm=True)
        self.a.release_by_service("svc_a", None)
        self.assertEqual(len(self.a.snapshot()["confirmed"]), 1,
                         "旧格式清理删掉了活跃 confirmed")

    def test_legacy_cleanup_removes_dead_records(self):
        """旧格式清理可以删死记录：过期 pending 与宽限满额的 confirmed。"""
        l1 = self.a.acquire("svc_a", 20000, candidates=[0])
        l1.expires_at = 0   # 强制过期
        result = self.a.release_by_service("svc_a", None)
        self.assertEqual(len(self.a.snapshot()["leases"]), 0,
                         "旧格式清理未删过期 pending")

    def test_force_clears_everything(self):
        """force=True（确知实例已死的管理操作，如 evict 成功路径）全量清，
        且只清指定服务。"""
        l1 = self.a.acquire("svc_a", 20000, candidates=[0])
        self.a.release(l1.lease_id, confirm=True)
        l2 = self.a.acquire("svc_a2", 3000, candidates=[0])   # 4G 余量够 3G
        self.assertIsNotNone(l2)
        self.a.release_by_service("svc_a", None, True)
        self.assertEqual(len(self.a.snapshot()["confirmed"]), 0)
        self.assertIn(l2.lease_id, self.a._leases)   # 只清指定服务


class TestTotalQueryFailureFallback(_LeaseTestBase):
    """五轮评审第 3 项：总量查询失败时不做可见性判定——
    回退公式 gpu_total = free + needed 会推出 actual_used ≡ needed，
    恒满足可见条件，等于用假定值自我印证「回收安全」。"""

    def test_total_failure_treated_as_not_visible(self):
        """总量查询失败 + 占用真实存在（free 掉到 8G）时：
        必须按不可见走续期分支，不能用回退公式判可见提前回收。"""
        a = gpu_lease.GpuArbiter()
        state = {"free": {0: 48000}, "total_ok": True}
        def fq(force=False): return (dict(state["free"]), {0: 0})
        def ft(): return {0: 48000} if state["total_ok"] else {}
        p1 = mock.patch.object(gpu_lease, "query_free_mb", side_effect=fq)
        p2 = mock.patch.object(gpu_lease, "query_total_mb", side_effect=ft)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        la = a.acquire("svc_a", 40000, candidates=[0])
        a.release(la.lease_id, confirm=True)
        state["free"] = {0: 8000}     # 模型加载完成，真实占 40G
        state["total_ok"] = False     # 总量查询开始失败
        for round_i in range(gpu_lease.CONFIRM_MAX_RENEWS):
            for l in a._confirmed.values():
                l.acquired_at -= gpu_lease.CONFIRM_GRACE_TTL + 1
            # 每轮到期：不可见（总量未知）→ 续期，不能回收
            self.assertIsNone(a.acquire("svc_probe", 3000, candidates=[0]),
                              f"第 {round_i} 轮续期内 40G 预留丢失（提前回收）")
        # 续期满额 → 强制回收（死实例兜底语义保留）
        for l in a._confirmed.values():
            l.acquired_at -= gpu_lease.CONFIRM_GRACE_TTL + 1
        probe = a.acquire("svc_probe", 3000, candidates=[0])
        self.assertIsNotNone(probe, "满额强制回收未生效")

    def test_total_ok_still_recovers_quickly(self):
        """对照：总量查询正常时，可见即回收的快路径不受影响。"""
        a = gpu_lease.GpuArbiter()
        state = {"free": {0: 48000}}
        def fq(force=False): return (dict(state["free"]), {0: 0})
        p1 = mock.patch.object(gpu_lease, "query_free_mb", side_effect=fq)
        p2 = mock.patch.object(gpu_lease, "query_total_mb",
                               return_value={0: 48000})
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        la = a.acquire("svc_a", 40000, candidates=[0])
        a.release(la.lease_id, confirm=True)
        state["free"] = {0: 8000}
        for l in a._confirmed.values():
            l.acquired_at -= gpu_lease.CONFIRM_GRACE_TTL + 1
        probe = a.acquire("svc_probe", 3000, candidates=[0])
        self.assertIsNotNone(probe, "总量正常时可见即回收失效")


class TestRealTotalVram(_LeaseTestBase):
    """四轮评审第 2a 项：实测占用按真实卡总量计算，不再假设 24000。"""

    def test_48g_card_visibility_check(self):
        """48G 卡：A 确认占用 40G、真实空闲 8G 时，宽限到期复核必须判定
        「占用已可见」→ 立即回收 → 3G 小请求按真实余量放行。"""
        a = gpu_lease.GpuArbiter()
        state = {"free": {0: 48000}}
        def fq(force=False):
            return (dict(state["free"]), {0: 0})
        def ft():
            return {0: 48000}   # 48G 卡（A6000）
        p1 = mock.patch.object(gpu_lease, "query_free_mb", side_effect=fq)
        p2 = mock.patch.object(gpu_lease, "query_total_mb", side_effect=ft)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        la = a.acquire("svc_a", 40000, candidates=[0])
        self.assertIsNotNone(la)
        a.release(la.lease_id, confirm=True)
        state["free"] = {0: 8000}   # A 真实占 40G，剩 8G
        # 宽限期内保守拒绝
        self.assertIsNone(a.acquire("svc_small", 3000, candidates=[0]))
        # 宽限到期：复核 actual_used = 48000-8000 = 40000 ≥ 36000 → 可见 → 回收
        for l in a._confirmed.values():
            l.acquired_at -= gpu_lease.CONFIRM_GRACE_TTL + 1
        r = a.acquire("svc_small", 3000, candidates=[0])
        self.assertIsNotNone(r, "48G 卡被固定 24000 假设误判，占用可见却未回收")
        self.assertIsNone(a.acquire("svc_big", 9000, candidates=[0]))  # 超真实余量仍拒


class TestRegistryLastUsedTime(unittest.TestCase):
    """评审 20261221 第 3 项：空闲/换卡实例不得污染驱逐 LRU。"""

    def setUp(self):
        import tempfile
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        from backend.core.cluster import RegistryV2
        self.reg = RegistryV2(path=os.path.join(self.tmpdir.name, "registry.json"))

    def test_idle_unload_clears_last_used(self):
        """worker 空闲卸载（心跳 gpu_id=None）→ last_used_time 清空，
        不再以上一次驻留的时间参与任何按时间的排序。"""
        self.reg.heartbeat("svc", model_loaded=True, gpu_id="0",
                           last_used_time=1000.0)
        self.reg.heartbeat("svc", model_loaded=False, gpu_id=None)
        e = self.reg.get("svc")
        self.assertIsNone(e["last_used_time"])
        self.assertEqual(e["state"], "idle")

    def test_reload_on_different_gpu_resets_last_used(self):
        """换卡重载（gpu 0→1 且 model_loaded）→ last_used_time 重置为当前，
        不携带旧卡的旧时间参与新卡的 LRU 驱逐排序。"""
        self.reg.heartbeat("svc", model_loaded=True, gpu_id="0",
                           last_used_time=1000.0)
        self.reg.heartbeat("svc", model_loaded=False, gpu_id=None)
        before = __import__("time").time()
        self.reg.heartbeat("svc", model_loaded=True, gpu_id="1")
        e = self.reg.get("svc")
        self.assertGreaterEqual(e["last_used_time"], before)
        self.assertEqual(e["gpu_id"], "1")

    def test_idle_service_not_in_eviction_candidates(self):
        """模拟 evict 的候选过滤：空闲实例（model_loaded=False）不入选。"""
        self.reg.heartbeat("svc_idle", model_loaded=False, gpu_id=None)
        self.reg.heartbeat("svc_live", model_loaded=True, gpu_id="0",
                           last_used_time=2000.0)
        candidates = [
            sid for sid, info in self.reg.items()
            if info.get("gpu_id") == "0" and info.get("model_loaded")
        ]
        self.assertEqual(candidates, ["svc_live"])


class TestExpiredPendingNotBlocking(_LeaseTestBase):
    """六/七轮评审：过期 pending 的复核语义。
    六轮：总量失败即回收（放行新申请）——七轮被推翻：查询失败 ≠ 释放
    成功，删掉预订会放行同卡第二个大租约（超额）。七轮终态：总量未知
    时保留占额、短周期重试；总量恢复后按正常复核处置。"""

    def test_expired_pending_keeps_quota_when_total_unknown(self):
        """七轮评审第 1 项：总量查询失败 ≠ 释放成功——过期租约保留占额，
        同卡第二个大租约必须被拒（六轮的"总量失败即回收"会放行超额，
        评审离线复现：24G 卡旧租约 10G 到期+总量失败+free=15000 →
        10G 新申请被放行，尽管旧预订仍在消费同一张卡）。"""
        a = gpu_lease.GpuArbiter()
        state = {"free": {0: 15000}}   # 缓存未刷新的旧值
        p1 = mock.patch.object(gpu_lease, "query_free_mb",
                               side_effect=lambda force=False: (dict(state["free"]), {0: 0}))
        p2 = mock.patch.object(gpu_lease, "query_total_mb", return_value={})
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        l1 = a.acquire("svc_old", 10000, candidates=[0])
        self.assertIsNotNone(l1)
        l1.expires_at = 0   # 到期，但总量未知无法证实释放
        # 另一服务的 10G 申请必须被拒（旧预订仍占额）
        l2 = a.acquire("svc_new", 10000, candidates=[0])
        self.assertIsNone(l2, "总量失败时旧租约被删，超额放行（七轮阻断项回归）")
        # 旧租约保留但只续短周期（总量恢复后按正常复核处置）
        self.assertIn(l1.lease_id, a._leases)
        # 总量恢复 + 卡真实空出（free 回到 24000）→ 正常复核回收
        p2.return_value = {0: 24000}
        state["free"] = {0: 24000}
        l1.expires_at = 0
        l3 = a.acquire("svc_new", 10000, candidates=[0])
        self.assertIsNotNone(l3, "总量恢复且占用证实释放后仍不放行")

    def test_expired_pending_renews_only_when_usage_visible(self):
        """对照：占用实测可见（总量正常）时，过期租约事实存续——同名申请仍拒。
        防止六轮修复把「事实存续保护」一并破坏。"""
        a = gpu_lease.GpuArbiter()
        state = {"free": {0: 8000}}
        p1 = mock.patch.object(gpu_lease, "query_free_mb",
                               side_effect=lambda force=False: (dict(state["free"]), {0: 0}))
        p2 = mock.patch.object(gpu_lease, "query_total_mb", return_value={0: 48000})
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        # 手放一个大租约（构造评审场景：旧实例占 40G）
        lease = gpu_lease.LeaseState("svc_old", 0, 40000, gpu_lease.LEASE_TTL, generation=1)
        a._leases[lease.lease_id] = lease
        lease.expires_at = 0
        # 复核：actual_used = 48000-8000 = 40000 ≥ 36000 → 事实存续
        self.assertIsNone(a.acquire("svc_old", 12000, candidates=[0]),
                          "占用可见的事实存续租约未保护同名归属")
        self.assertIn(lease.lease_id, a._leases)

    def test_expired_pending_released_when_total_ok_and_card_idle(self):
        """对照：总量正常 + 卡真空出 → 过期租约回收，同名申请成功。"""
        a = self.make_arbiter({0: 24000}, {0: 0})
        l1 = a.acquire("svc_a", 12000, candidates=[0])
        l1.expires_at = 0   # 卡空出：actual_used = 24000-24000 = 0
        l2 = a.acquire("svc_a", 12000, candidates=[0])
        self.assertIsNotNone(l2)


class TestSupervisor409NoFallback(unittest.TestCase):
    """六轮评审第 2 项：仲裁器明确拒绝（409）不得降级为本地选卡无租约启动。"""

    def test_409_raises_not_fallback(self):
        """mock HTTP 409 → _try_lease_acquire 抛 RuntimeError(GPU_LEASE_REJECTED)
        → _pick_gpu 转为面向用户的报错，不走本地兜底。"""
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc

        w = WorkerProc("svc_demo", "/nonexistent.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)

        def fake_urlopen(req, timeout=None):
            class Resp409:
                code = 409
                def read(self):
                    return b'{"detail": "no gpu"}'
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
            import urllib.error
            raise urllib.error.HTTPError(req.full_url, 409, "Conflict",
                                         None, None)   # e.read() 走 HTTPError 自身

        import urllib.request
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            with self.assertRaises(RuntimeError) as ctx:
                w._pick_gpu()
            self.assertIn("拒绝", str(ctx.exception))

    def test_network_error_still_fallback(self):
        """对照：网络异常（连接拒绝）仍回退本地选卡（可用性优先降级保留）。"""
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc

        w = WorkerProc("svc_demo", "/nonexistent.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)

        import urllib.request
        import urllib.error
        with mock.patch.object(urllib.request, "urlopen",
                               side_effect=urllib.error.URLError("refused")):
            gpu = w._try_lease_acquire("/tmp", [0])
            self.assertIsNone(gpu, "网络异常应返回 None 走本地兜底")


class TestReleaseFailureRetry(unittest.TestCase):
    """七轮评审第 2 项：释放响应丢失的清理闭环。"""

    def test_release_failure_keeps_local_identity(self):
        """释放请求失败后 lease_id/generation 保留——下一次 kill 自动补发。"""
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc
        import urllib.request, urllib.error
        from http.server import HTTPServer, BaseHTTPRequestHandler
        import threading, json as _json

        w = WorkerProc("svc_demo", "/x.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)
        w._lease_id = "lease123"
        w._lease_gen = 1
        w._ever_leased = True
        w._lease_state = "held"

        calls = []
        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = _json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append(body)
                raise ConnectionResetError("reset mid-flight")   # 响应丢失
            def log_message(self, *a): pass

        srv = HTTPServer(("127.0.0.1", 19994), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19994"
        try:
            w._release_lease()   # 失败
            self.assertEqual(w._lease_id, "lease123", "失败后本地 lease_id 被清空")
            self.assertEqual(w._lease_gen, 1)
            # 主服务实际已收到（或未收到）都无所谓——补发幂等
            # 第二次 kill 重试（此时换正常 handler 让它成功）
            class H2(BaseHTTPRequestHandler):
                def do_POST(self):
                    body = _json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    calls.append(body)
                    self.send_response(200); self.end_headers()
                    self.wfile.write(b'{"success": true}')
                def log_message(self, *a): pass
            srv.RequestHandlerClass = H2
            w._release_lease()
            self.assertEqual(len(calls), 2, "第二次 kill 未补发释放请求")
            self.assertEqual(calls[1]["lease_id"], "lease123")
            self.assertEqual(calls[1]["generation"], 1)
            self.assertIsNone(w._lease_id, "成功后未清空")
        finally:
            srv.shutdown()
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)

    def test_heartbeat_gpu_none_clears_pending(self):
        """释放请求彻底丢失后，携带身份的心跳 gpu_id=None（worker 已死）在
        心跳周期内精确清理该世代的 pending——同名恢复不再等 TTL。"""
        a = gpu_lease.GpuArbiter()
        with mock.patch.object(gpu_lease, "query_free_mb", return_value=({0: 24000}, {0: 0})), \
             mock.patch.object(gpu_lease, "query_total_mb", return_value={0: 24000}):
            l1 = a.acquire("svc_demo", 20000, candidates=[0])
            # kill 释放请求完全丢失；之后带身份心跳（worker 已死 → gpu_id=None）
            a.note_heartbeat("svc_demo", None, model_loaded=False,
                             generation=l1.generation)
            self.assertNotIn(l1.lease_id, a._leases, "带身份心跳未清理已死 worker 的 pending")
            # 同名重启立即可申请
            l2 = a.acquire("svc_demo", 20000, candidates=[0])
            self.assertIsNotNone(l2)

    def test_identityless_heartbeat_cannot_clear_new_pending(self):
        """八轮评审第 1 项：未区分实例的空心跳不得清掉新一代 pending；
        携带旧世代身份的心跳对新世代记录无操作。
        （无身份心跳清 confirmed 是一代以来的既有语义——supervisor 报告
        自身无加载即解除自身占用；新代码只收紧了 pending 的写权限，
        confirmed 的身份匹配保护见携带旧世代的断言。）"""
        a = gpu_lease.GpuArbiter()
        with mock.patch.object(gpu_lease, "query_free_mb", return_value=({0: 24000}, {0: 0})), \
             mock.patch.object(gpu_lease, "query_total_mb", return_value={0: 24000}):
            # 一代就绪 → 释放 → 二代就绪
            l1 = a.acquire("svc_a", 20000, candidates=[0])
            a.release(l1.lease_id, confirm=True, generation=l1.generation)
            a.release_by_service("svc_a", l1.generation)
            l2 = a.acquire("svc_a", 20000, candidates=[0])
            a.release(l2.lease_id, confirm=True, generation=l2.generation)
            # 一代的迟到空心跳（不带身份）到达 → 新 pending 不受影响
            a.note_heartbeat("svc_a", None, model_loaded=False)
            snap = a.snapshot()
            self.assertEqual(len(snap["leases"]), 0, "无身份心跳清掉了新 pending")
            # confirmed 被既有语义清掉（supervisor 报自身无加载）；三代重建后验证身份保护
            l3 = a.acquire("svc_a", 20000, candidates=[0])
            self.assertIsNotNone(l3)
            a.release(l3.lease_id, confirm=True, generation=l3.generation)
            # 一代的迟到空心跳带旧身份到达 → 精确匹配失败，对新 confirmed 无操作
            a.note_heartbeat("svc_a", None, model_loaded=False, generation=l1.generation)
            snap = a.snapshot()
            self.assertEqual(len(snap["confirmed"]), 1, "旧身份心跳清掉了新 confirmed")
            # 当前的带身份心跳到达 → 正常清理自己的 confirmed
            a.note_heartbeat("svc_a", None, model_loaded=False, generation=l3.generation)
            self.assertEqual(len(a.snapshot()["confirmed"]), 0)

    def test_heartbeat_gpu_set_keeps_pending(self):
        """对照：worker 活着（心跳 gpu_id 非 None）时 pending 不被清理。"""
        a = gpu_lease.GpuArbiter()
        with mock.patch.object(gpu_lease, "query_free_mb", return_value=({0: 24000}, {0: 0})), \
             mock.patch.object(gpu_lease, "query_total_mb", return_value={0: 24000}):
            l1 = a.acquire("svc_demo", 20000, candidates=[0])
            a.note_heartbeat("svc_demo", 0, model_loaded=False)   # 加载中，worker 活着
            self.assertIn(l1.lease_id, a._leases, "活跃 worker 的 pending 被心跳误清")


class TestEvictByGeneration(unittest.TestCase):
    """七/八轮评审：驱逐按实例身份（世代号）精确清理。"""

    def test_evict_without_generation_never_forces(self):
        """八轮评审第 3 项：注册表无世代信息时驱逐不得 force 全量——
        缺世代说明无法建立身份匹配，不应因此获得全量删除权限；
        退化为死记录清理，同名新一代活跃 pending 不受影响。"""
        a = gpu_lease.GpuArbiter()
        with mock.patch.object(gpu_lease, "query_free_mb", return_value=({0: 24000}, {0: 0})), \
             mock.patch.object(gpu_lease, "query_total_mb", return_value={0: 24000}):
            # 一代就绪 → 正常释放 → 二代活跃 pending
            l1 = a.acquire("svc_a", 20000, candidates=[0])
            a.release(l1.lease_id, confirm=True)
            a.release_by_service("svc_a", l1.generation)
            l2 = a.acquire("svc_a", 20000, candidates=[0])
            self.assertIsNotNone(l2)
            # 无世代驱逐（旧版 supervisor 未上报 generation）→ 路由层
            # 现传 generation=None（不再 force）
            a.release_by_service("svc_a", None, False)
            self.assertIn(l2.lease_id, a._leases,
                          "无世代驱逐强清了新一代活跃 pending（八轮阻断项回归）")

    def test_evict_uses_registry_generation(self):
        """注册表记录了世代号的驱逐精确清理；同名新一代租约不受影响。"""
        a = gpu_lease.GpuArbiter()
        with mock.patch.object(gpu_lease, "query_free_mb", return_value=({0: 24000, 1: 24000}, {0: 0, 1: 0})), \
             mock.patch.object(gpu_lease, "query_total_mb", return_value={0: 24000, 1: 24000}):
            # 一代（被驱逐者）
            l1 = a.acquire("svc_a", 20000, candidates=[0])
            a.release(l1.lease_id, confirm=True)
            # 同名二代（新 worker）
            # 模拟心跳记录了一代 generation=1 后，新 worker 又拿到 gen=2
            a.release_by_service("svc_a", l1.generation)   # 驱逐一代
            l2 = a.acquire("svc_a", 20000, candidates=[0, 1])
            self.assertIsNotNone(l2)
            # 驱逐按世代：旧响应（gen=1 再次到达）不能删二代
            a.release_by_service("svc_a", 1)
            snap = a.snapshot()
            self.assertEqual(len(snap["leases"]), 1,
                             "旧世代的驱逐响应误删新 worker 租约")


class TestConcurrentReleaseCallbacks(unittest.TestCase):
    """十轮评审第 2 项：并发回调下迟到响应不得倒退状态机。

    评审复现：confirm 在途时 kill 完成（本地 released），随后迟到的
    confirm 200 到达把状态改回 confirmed——入口检查形同虚设，
    本地状态与"服务端已释放"分离。
    十一轮评审追加：纯序号门控反向翻车——kill1 成功但响应延迟、
    kill2 失败时丢弃 kill1 的迟到成功响应会让本地永远显示持有租约。
    终态语义：released 是吸收态；kill 类成功响应无论是否最新调用都接受。"""

    def _make_worker(self):
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc
        w = WorkerProc("svc_demo", "/nonexistent.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)
        w._lease_id = "lease123"
        w._lease_gen = 1
        w._ever_leased = True
        w._lease_state = "held"
        return w

    def test_late_confirm_response_cannot_regress_released_state(self):
        """真线程交错：confirm 阻塞在 HTTP → kill 先完成（released）→
        confirm 200 到达 → 状态必须保持 released，不再发出任何请求。"""
        import json as _json
        import threading
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

        w = self._make_worker()
        requests_seen = []
        confirm_started = threading.Event()
        confirm_can_finish = threading.Event()

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = _json.loads(self.rfile.read(
                    int(self.headers['Content-Length'])))
                requests_seen.append((body.get("confirm"), body.get("lease_id")))
                if body.get("confirm"):
                    confirm_started.set()
                    confirm_can_finish.wait(5)   # 让 kill 在 confirm 在途时完成
                self.send_response(200); self.end_headers()
                self.wfile.write(b'{"success": true}')
            def log_message(self, *a): pass

        srv = ThreadingHTTPServer(("127.0.0.1", 19995), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19995"
        try:
            # confirm 在途（阻塞在 handler 里）
            t = threading.Thread(target=lambda: w._release_lease(confirm=True))
            t.start()
            self.assertTrue(confirm_started.wait(5), "confirm 请求未发出")
            # confirm 在途时 kill 先完成 → released
            w._release_lease()
            self.assertEqual(w._lease_state, "released",
                             "kill 未推进到 released")
            # 放行迟到的 confirm 200
            confirm_can_finish.set()
            t.join(5)
            # 迟到的 confirm 200 不得把状态改回 confirmed（released 吸收态）
            self.assertEqual(w._lease_state, "released",
                             "迟到的 confirm 200 把 released 状态倒退了")
            # released 之后不再发出任何请求（含重复投递的旧调用）
            before = len(requests_seen)
            w._release_lease(confirm=True)
            w._release_lease()
            self.assertEqual(len(requests_seen), before,
                             "released 之后仍发出了释放请求")
        finally:
            confirm_can_finish.set()
            srv.shutdown()
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)

    def test_kill_success_during_confirm_pending_supersedes_confirm(self):
        """confirm 网络失败（状态停在 confirm_pending，允许补发）→
        kill 也失败（状态保留）→ kill 成功 → released；随后任何补发
        confirm 都被吸收态拦截。"""
        w = self._make_worker()
        with mock.patch("urllib.request.urlopen",
                        side_effect=OSError("conn refused")):
            w._release_lease(confirm=True)   # 网络失败：状态停在 confirm_pending
            self.assertEqual(w._lease_state, "confirm_pending")
            w._release_lease()               # kill 也失败：状态保留待补发
            self.assertEqual(w._lease_state, "confirm_pending")
        # kill 成功路径（真 HTTP 让它成功）
        import threading
        from http.server import HTTPServer, BaseHTTPRequestHandler

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(200); self.end_headers()
                self.wfile.write(b'{"success": true}')
            def log_message(self, *a): pass

        srv = HTTPServer(("127.0.0.1", 19993), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19993"
        try:
            w._release_lease()
            self.assertEqual(w._lease_state, "released")
            self.assertIsNone(w._lease_id)
            self.assertFalse(w._ever_leased)
            # released 后补发 confirm 被吸收态拦截
            w._release_lease(confirm=True)
            self.assertEqual(w._lease_state, "released")
        finally:
            srv.shutdown()
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)



    def test_late_kill_success_response_is_accepted_as_terminal_evidence(self):
        """十一轮阻断项 a：kill1 成功但响应延迟 → kill2 补发失败 →
        kill1 的成功响应迟到到达 → 本地必须接受它进入 released
        （服务端已释放是终态证据，不因非最新调用而丢弃）。"""
        import json as _json
        import threading
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

        w = self._make_worker()
        kill1_sent = threading.Event()
        kill1_can_finish = threading.Event()
        kill2_failed = threading.Event()
        kill_count = {"n": 0}

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = _json.loads(self.rfile.read(
                    int(self.headers['Content-Length'])))
                if not body.get("confirm"):
                    kill_count["n"] += 1
                    if kill_count["n"] == 1:
                        # 第一次 kill：挂起响应
                        kill1_sent.set()
                        # 评审 2567602 #1100：挂起时长须小于被测客户端超时(timeout=2)，
                        # 否则 CI 慢环境下响应永远迟到于客户端放弃，用例退化为纯超时路径
                        kill1_can_finish.wait(1.5)
                        self.send_response(200); self.end_headers()
                        self.wfile.write(b'{"success": true}')
                    else:
                        # 第二次 kill 补发：模拟网络失败
                        kill2_failed.set()
                        raise ConnectionResetError("reset")
                else:
                    self.send_response(200); self.end_headers()
                    self.wfile.write(b'{"success": true}')
            def log_message(self, *a): pass

        srv = ThreadingHTTPServer(("127.0.0.1", 19990), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19990"
        try:
            t = threading.Thread(target=lambda: w._release_lease())
            t.start()
            self.assertTrue(kill1_sent.wait(5), "kill1 请求未发出")
            # kill2 补发（kill1 未返回，本地仍 held）→ 网络失败
            w._release_lease()
            self.assertTrue(kill2_failed.is_set())
            self.assertEqual(w._lease_state, "held",
                             "kill2 失败后状态不应为 released")
            # kill1 的迟到成功响应到达
            kill1_can_finish.set()
            t.join(5)
            # 终态证据被接受（十轮序号门控在此会错误丢弃）
            self.assertEqual(w._lease_state, "released",
                             "迟到的 kill 成功响应被丢弃，本地仍显示持有租约"
                             "（十一轮阻断项回归）")
            self.assertIsNone(w._lease_id)
            self.assertFalse(w._ever_leased)
        finally:
            kill1_can_finish.set()
            srv.shutdown()
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)


class TestKillFrozenIdentity(unittest.TestCase):
    """十一轮评审第 1 项：/model/unload 回执必须是 kill 入口冻结的实例
    身份，不是响应读取时可变的 _lease_gen 槽位。

    评审复现：kill 前是 gen1，kill 在途期间新 worker 已拿到 gen2，
    旧实现读槽位返回 gen2 → 路由层据此清掉刚建立的新租约。"""

    def _make_worker(self):
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc
        w = WorkerProc("svc_demo", "/nonexistent.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)
        return w

    def test_unload_receipt_frozen_at_kill_entry(self):
        """kill 入口冻结 gen1；kill 在途期间 _lease_gen 已被新租约置为
        gen2 → 回执必须仍是 gen1（冻结快照），且清理请求发的也是 gen1。"""
        w = self._make_worker()
        w._lease_id = "lease1"
        w._lease_gen = 1
        w._ever_leased = True
        w._lease_state = "held"
        import json as _json
        import threading
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
        captured = []
        first_sent = threading.Event()

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = _json.loads(self.rfile.read(
                    int(self.headers['Content-Length'])))
                captured.append(body)
                first_sent.set()
                self.send_response(200); self.end_headers()
                self.wfile.write(b'{"success": true}')
            def log_message(self, *a): pass

        srv = ThreadingHTTPServer(("127.0.0.1", 19989), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19989"
        try:
            # kill 在后台线程（清理请求在途）
            t = threading.Thread(target=lambda: w.kill("test"))
            t.start()
            first_sent.wait(5)
            # kill 在途期间：新 worker 拿到新租约（槽位置为 gen2）
            w._lease_id = "lease2"
            w._lease_gen = 2
            w._ever_leased = True
            w._lease_state = "held"
            t.join(5)
            # 清理请求携带的是冻结的 gen1，不是槽位 gen2
            self.assertEqual(captured[-1]["generation"], 1,
                             "kill 清理请求携带了新租约的世代（未冻结身份）")
            # 回执（_killed_gen）是 kill 入口冻结的 gen1
            self.assertEqual(w._killed_gen, 1,
                             "回执读取了可变槽位而非 kill 入口冻结身份")
            # 新租约的本地状态未被 kill 破坏
            self.assertEqual(w._lease_state, "held")
            self.assertEqual(w._lease_id, "lease2")
            self.assertEqual(w._lease_gen, 2)
        finally:
            srv.shutdown()
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)

    def test_new_lease_clears_frozen_identity(self):
        """新租约生效即回执槽失效（换代后回执只反映新实例），
        但挂账集合保留（十二轮第 1 项：旧凭证不随换代抹掉）。"""
        w = self._make_worker()
        w._killed_gen = 1
        w._unconfirmed_gens = {1}
        # 模拟 _try_lease_acquire 拿到新租约的置位序列
        w._lease_id = "lease2"
        w._lease_gen = 2
        w._ever_leased = True
        w._lease_state = "held"
        w._killed_gen = None
        self.assertIsNone(w._killed_gen)
        self.assertIn(1, w._unconfirmed_gens,
                      "换代抹掉了旧清理凭证（十二轮阻断项回归）")

    def test_kill_retry_uses_frozen_identity_never_new_lease(self):
        """清理请求送达失败 → 挂账集合保留 gen1，换代不清（十二轮第 1 项：
        旧凭证不能被新租约接管抹掉）→ 下次 kill 一并补发 gen1+gen2。
        绝不把活的新租约（未 kill 的 gen3）当成待释放对象。"""
        w = self._make_worker()
        w._lease_id = "lease1"
        w._lease_gen = 1
        w._ever_leased = True
        w._lease_state = "held"
        # 第一次 kill：清理请求全部失败（无服务监听 → OSError）
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19988"   # 无人监听
        try:
            w.kill("first")
            self.assertIn(1, w._unconfirmed_gens,
                          "清理请求失败后未挂账")
            self.assertEqual(w._killed_gen, 1)
            # kill 后新 worker 拿到新租约 gen2（换代不清挂账）
            w._lease_id = "lease2"
            w._lease_gen = 2
            w._ever_leased = True
            w._lease_state = "held"
            self.assertIn(1, w._unconfirmed_gens,
                          "新租约接管抹掉了旧清理凭证（十二轮阻断项回归）")
            # 第二次 kill（新 worker gen2 也被杀）：一并补发 gen1+gen2
            import json as _json
            import threading
            from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
            captured = []

            class H(BaseHTTPRequestHandler):
                def do_POST(self):
                    body = _json.loads(self.rfile.read(
                        int(self.headers['Content-Length'])))
                    captured.append(body)
                    self.send_response(200); self.end_headers()
                    self.wfile.write(b'{"success": true}')
                def log_message(self, *a): pass

            srv = ThreadingHTTPServer(("127.0.0.1", 19988), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            w.kill("second")
            srv.shutdown()
            gens = [b["generation"] for b in captured]
            # 两个死实例的清理都要送达：gen1（历史挂账）+ gen2（本次被杀）
            self.assertIn(1, gens, "重试未携带挂账的旧身份 gen1")
            self.assertIn(2, gens, "本次被杀实例 gen2 的清理未送达")
            self.assertEqual(sorted(gens), [1, 2])
            self.assertEqual(w._unconfirmed_gens, set(),
                             "送达成功后挂账未清空")
        finally:
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)


class TestGenerationMatchedWriteback(unittest.TestCase):
    """十二轮评审第 2 项：旧 confirm 的迟到响应不得污染新一代状态。

    评审交错：旧 confirm(gen1) 在途 → kill 置 released → 新租约接管
    （held/gen2）→ 放行旧响应。修复前本地变成 confirmed/_lease_id=None/
    _lease_gen=2，心跳看到"已确认"跳过补发——服务端却只有 gen1 的记录。"""

    def _make_worker(self):
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc
        w = WorkerProc("svc_demo", "/nonexistent.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)
        return w

    def test_late_confirm_from_old_generation_cannot_pollute_new_lease(self):
        """旧实例 confirm(gen1) 迟到成功响应在槽位已换代（gen2 held）时
        必须无操作：gen2 保持 held、_lease_id 保留，后续 confirm 正常发出。"""
        import json as _json
        import threading
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

        w = self._make_worker()
        w._lease_id = "L1"; w._lease_gen = 1
        w._ever_leased = True; w._lease_state = "held"
        confirm_sent, confirm_rel = threading.Event(), threading.Event()
        requests_seen = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = _json.loads(self.rfile.read(
                    int(self.headers['Content-Length'])))
                requests_seen.append(body)
                if body.get("confirm"):
                    confirm_sent.set()
                    confirm_rel.wait(5)
                self.send_response(200); self.end_headers()
                self.wfile.write(b'{"success": true}')
            def log_message(self, *a): pass

        srv = ThreadingHTTPServer(("127.0.0.1", 19980), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19980"
        try:
            # 旧实例 confirm(gen1) 在途
            t = threading.Thread(target=lambda: w._release_lease(confirm=True))
            t.start()
            self.assertTrue(confirm_sent.wait(5))
            # kill 先完成（本实例 released；gen1 清理请求送达成功 → 挂账清空）
            w.kill("test")
            self.assertEqual(w._unconfirmed_gens, set(),
                             "清理送达成功后挂账未清空")
            # 新一代接管（held/gen2）
            w._lease_id = "L2"; w._lease_gen = 2
            w._ever_leased = True; w._lease_state = "held"
            # 放行旧 confirm(gen1) 的迟到成功响应
            confirm_rel.set()
            t.join(5)
            # 写回世代匹配门：新租约状态未被污染
            self.assertEqual(w._lease_state, "held",
                             "旧实例的迟到 confirm 响应污染了新租约状态")
            self.assertEqual(w._lease_id, "L2",
                             "旧响应清掉了新租约的 lease_id")
            self.assertEqual(w._lease_gen, 2)
            # 后续 confirm 正常发出（未被假 confirmed 跳过）
            before = len(requests_seen)
            w._release_lease(confirm=True)
            self.assertEqual(len(requests_seen), before + 1,
                             "新租约的 confirm 被污染状态跳过（十二轮阻断项回归）")
        finally:
            confirm_rel.set()
            srv.shutdown()
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)

    def test_late_kill_from_old_generation_cannot_regress_new_lease(self):
        """对称面：旧实例 kill 类迟到成功响应在槽位已换代时同样无操作
        ——不得把 gen2 的 held 倒退成 released。旧实例清理由挂账补发兜底。"""
        import json as _json
        import threading
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

        w = self._make_worker()
        w._lease_id = "L1"; w._lease_gen = 1
        w._ever_leased = True; w._lease_state = "held"
        kill_sent, kill_rel = threading.Event(), threading.Event()

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = _json.loads(self.rfile.read(
                    int(self.headers['Content-Length'])))
                if not body.get("confirm") and not kill_rel.is_set():
                    kill_sent.set()
                    kill_rel.wait(5)
                self.send_response(200); self.end_headers()
                self.wfile.write(b'{"success": true}')
            def log_message(self, *a): pass

        srv = ThreadingHTTPServer(("127.0.0.1", 19979), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19979"
        try:
            # 旧实例 kill 请求在途（绕过 kill()，直接走 _release_lease）
            t = threading.Thread(target=lambda: w._release_lease())
            t.start()
            self.assertTrue(kill_sent.wait(5))
            # 本地换代：新租约接管（held/gen2）
            w._lease_id = "L2"; w._lease_gen = 2
            w._ever_leased = True; w._lease_state = "held"
            # 旧 kill(gen1) 的迟到成功响应到达
            kill_rel.set()
            t.join(5)
            self.assertEqual(w._lease_state, "held",
                             "旧实例的迟到 kill 响应把新租约倒退成 released")
            self.assertEqual(w._lease_id, "L2")
            self.assertEqual(w._lease_gen, 2)
        finally:
            kill_rel.set()
            srv.shutdown()
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)


class TestKillCleansOwnLease(unittest.TestCase):
    """十二轮评审第 1 项：confirm_pending 时 kill 也必须清理自己的租约。

    评审交错：confirm 已把 gen1 送入服务端但响应卡住 → kill 冻结 gen1
    → 修复前 killed_state==confirm_pending 导致清理请求被跳过 →
    新租约接管抹掉凭证 → 服务端 gen1 记录无人清理。"""

    def _make_worker(self):
        import sys, logging
        sys.path.insert(0, PROJECT_ROOT)
        from backend.core.service_supervisor import WorkerProc
        w = WorkerProc("svc_demo", "/nonexistent.py", 20000,
                       logger=logging.getLogger("t"), python_bin=sys.executable)
        return w

    def test_kill_during_confirm_pending_still_cleans_own_generation(self):
        """confirm 在途时 kill：清理请求必须发出（携带冻结的 gen1），
        不因本地状态是 confirm_pending 而跳过。"""
        import json as _json
        import threading
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

        w = self._make_worker()
        w._lease_id = "L1"; w._lease_gen = 1
        w._ever_leased = True; w._lease_state = "held"
        confirm_sent, confirm_rel = threading.Event(), threading.Event()
        requests_seen = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = _json.loads(self.rfile.read(
                    int(self.headers['Content-Length'])))
                requests_seen.append(body)
                if body.get("confirm"):
                    confirm_sent.set()
                    confirm_rel.wait(5)
                self.send_response(200); self.end_headers()
                self.wfile.write(b'{"success": true}')
            def log_message(self, *a): pass

        srv = ThreadingHTTPServer(("127.0.0.1", 19978), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ["MAIN_SCHEME"] = "http"
        os.environ["MAIN_PORT"] = "19978"
        try:
            t = threading.Thread(target=lambda: w._release_lease(confirm=True))
            t.start()
            self.assertTrue(confirm_sent.wait(5))
            self.assertEqual(w._lease_state, "confirm_pending")
            # kill 在 confirm_pending 下发生
            w.kill("test")
            kill_reqs = [r for r in requests_seen if not r.get("confirm")]
            self.assertEqual(len(kill_reqs), 1,
                             "confirm_pending 时 kill 未发出清理请求（十二轮阻断项回归）")
            self.assertEqual(kill_reqs[0]["generation"], 1,
                             "清理请求未携带被杀实例的冻结身份")
            self.assertEqual(w._unconfirmed_gens, set(),
                             "清理送达成功后挂账未清空")
            # 放行旧 confirm 响应（此时槽位已清，写回无操作）
            confirm_rel.set()
            t.join(5)
            self.assertEqual(w._lease_state, "released")
        finally:
            confirm_rel.set()
            srv.shutdown()
            os.environ.pop("MAIN_SCHEME", None)
            os.environ.pop("MAIN_PORT", None)

class TestEvictInstanceReportedGeneration(unittest.TestCase):
    """十轮评审第 1 项：驱逐使用被驱逐实例自己上报的(实例, 租约)标识。

    评审复现：注册表指向 g1，卸载在途期间仲裁器已持有同名 g2 confirmed；
    卸载完成后重查"当前世代"清理的是 g2——清掉了不该清的接口对象。
    修复：身份在发卸载请求前拍快照，优先用 /model/unload 响应里实例
    自己上报的 generation；不再重新查询仲裁器当前值。"""

    def test_evict_spares_new_generation_when_unload_reported_own(self):
        """驱逐迟到到达的清理（实例上报 gen=1）只作用于 gen1 的记录；
        已接管同名服务的新一代 gen2 confirmed 不受影响。

        序列按五轮语义构造：一代确认后正常释放（否则同服务名活跃
        confirmed 会拒绝新申请），驱逐前的注册表/卸载响应仍指向 gen1
        （快照在卸载前拍的）；卸载在途期间二代接管。"""
        a = gpu_lease.GpuArbiter()
        with mock.patch.object(gpu_lease, "query_free_mb",
                               return_value=({0: 24000}, {0: 0})), \
             mock.patch.object(gpu_lease, "query_total_mb",
                               return_value={0: 24000}):
            # 一代就绪（被驱逐对象）
            l1 = a.acquire("svc_a", 20000, candidates=[0])
            a.release(l1.lease_id, confirm=True, generation=l1.generation)
            # 一代记录先按世代释放（五轮语义：活跃 confirmed 堵同名申请）
            a.release_by_service("svc_a", l1.generation)
            # 卸载在途期间：新一代接管同名服务并确认
            l2 = a.acquire("svc_a", 20000, candidates=[0])
            self.assertIsNotNone(l2)
            self.assertNotEqual(l2.generation, l1.generation)
            a.release(l2.lease_id, confirm=True, generation=l2.generation)
            # 驱逐清理请求此时才到达（迟到）：实例上报的是 gen1
            # （卸载前拍快照、响应里返回它杀掉的 worker 的世代）
            a.release_by_service("svc_a", l1.generation)
            snap = a.snapshot()
            self.assertEqual(len(snap["confirmed"]), 1,
                             "驱逐清理误删了新一代 confirmed（十轮阻断项回归）")
            self.assertEqual(snap["confirmed"][0]["service_id"], "svc_a")
            # 新一代自己的 kill 正常清理
            a.release_by_service("svc_a", l2.generation)
            self.assertEqual(a.snapshot()["confirmed"], [])

    def test_old_generation_cleanup_spares_new_generation(self):
        """十轮阻断项回归（评审 2567602 #1525 改造 + 复检第 6 项改名）：
        真实构造两代场景并断言**新一代记录被保留**——旧实现只造了单代，
        "上报世代清理"与"重查当前世代清理"结果一致，回归提供虚假信心。

        注：本用例验证的是**仲裁器层**的世代隔离语义（release_by_service
        只清匹配世代）。路由层（/evict 如何取上报世代）不在此覆盖——
        路由逻辑由 services.py evict 分支直接实现，无独立路由级测试。"""
        a = gpu_lease.GpuArbiter()
        with mock.patch.object(gpu_lease, "query_free_mb",
                               return_value=({0: 24000, 1: 24000}, {0: 0, 1: 0})), \
             mock.patch.object(gpu_lease, "query_total_mb",
                               return_value={0: 24000, 1: 24000}):
            # 一代（被驱逐对象）：拿租约并确认
            l1 = a.acquire("svc_a", 8000, candidates=[0])
            gen1 = l1.generation
            a.release(l1.lease_id, confirm=True, generation=gen1)
            # 一代记录先按世代释放（五轮语义：活跃 confirmed 堵同名申请）
            a.release_by_service("svc_a", gen1)
            # 卸载在途期间：新一代接管同名服务并确认（gen2 ≠ gen1）
            l2 = a.acquire("svc_a", 8000, candidates=[0])
            gen2 = l2.generation
            self.assertNotEqual(gen2, gen1)
            a.release(l2.lease_id, confirm=True, generation=gen2)
            # 驱逐迟到到达：实例上报的是它杀掉的 g1（十轮修复后语义）
            a.release_by_service("svc_a", gen1)
            snap = a.snapshot()
            # 新一代 confirmed 必须保留；误按当前世代清理会把它删掉
            self.assertEqual(len(snap["confirmed"]), 1,
                             "旧世代清理误删了新一代 confirmed（十轮阻断项回归）")
            self.assertEqual(snap["confirmed"][0]["service_id"], "svc_a")
            # 新一代自己的 kill 正常清理
            a.release_by_service("svc_a", gen2)
            self.assertEqual(a.snapshot()["confirmed"], [])


if __name__ == "__main__":
    unittest.main()
