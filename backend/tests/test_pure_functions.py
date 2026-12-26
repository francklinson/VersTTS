#!/usr/bin/env python3
"""纯函数单测：gpu_picker / service_supervisor 端口分配 / 任务超时换算。

这三个函数不依赖 GPU 与网络（gpu_picker 查询原语在测试里 monkeypatch 掉），
是评审 P1-8 指出的「零成本高价值」测试点：
  - alloc_worker_table 静态端口表无冲突（P1-4：哈希取模曾有 seedvc/meanvc 撞 8440）
  - _compute_task_timeout 覆盖 audiocpp 家族（P1-9：曾让音乐生成必超时）
  - pick_free_gpu 邻居惩罚逻辑（评审表扬的设计，配测试防回归）

运行：cd VersTTS && python -m pytest backend/tests/ -q（根 conftest.py 自动注入测试密钥）
（unittest 跑法：export VERSTTS_JWT_SECRET_KEY=$(cat .jwt_secret) && python -m unittest discover -s backend/tests -t .）
（pytest 未列入 requirements 时也可：python -m unittest backend.tests.test_pure_functions）
"""

import os
import sys
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


# ==================== alloc_worker_port ====================

class TestAllocWorkerPort(unittest.TestCase):
    """P1-4：静态端口表替换哈希取模。"""

    def setUp(self):
        from backend.core import service_supervisor as ss
        self.ss = ss

    def test_static_table_has_no_duplicates(self):
        vals = list(self.ss.WORKER_PORT_TABLE.values())
        self.assertEqual(len(vals), len(set(vals)),
                         "静态表端口重复：" + str(
                             [p for p in set(vals) if vals.count(p) > 1]))

    def test_table_inside_worker_range(self):
        for svc, port in self.ss.WORKER_PORT_TABLE.items():
            self.assertTrue(self.ss.WORKER_PORT_RANGE[0] <= port <= self.ss.WORKER_PORT_RANGE[1],
                            f"{svc} 端口 {port} 超出 worker 端口池")

    def test_seedvc_meanvc_no_longer_collide(self):
        """哈希版本的真实冲突现场：seedvc/meanvc 同得 8440。"""
        self.assertNotEqual(self.ss.WORKER_PORT_TABLE["seedvc"],
                            self.ss.WORKER_PORT_TABLE["meanvc"])

    def test_known_service_gets_static_port(self):
        # 占用探测打桩：一律返回空闲
        with mock.patch.object(self.ss, "_port_free", return_value=True):
            self.assertEqual(self.ss.alloc_worker_port("seedvc"),
                             self.ss.WORKER_PORT_TABLE["seedvc"])

    def test_static_port_occupied_falls_back(self):
        """静态端口被占（旧 worker 未死）时兜底探测，不能直接失败。"""
        def fake_free(port):
            return port != self.ss.WORKER_PORT_TABLE["seedvc"]
        with mock.patch.object(self.ss, "_port_free", side_effect=fake_free):
            got = self.ss.alloc_worker_port("seedvc")
        self.assertNotEqual(got, self.ss.WORKER_PORT_TABLE["seedvc"])
        self.assertTrue(self.ss.WORKER_PORT_RANGE[0] <= got <= self.ss.WORKER_PORT_RANGE[1])

    def test_unknown_service_sequential_probe(self):
        """表外新服务回退顺序探测，且不占用静态表端口。"""
        with mock.patch.object(self.ss, "_port_free", return_value=True):
            got = self.ss.alloc_worker_port("brand_new_service")
        self.assertNotIn(got, self.ss.WORKER_PORT_TABLE.values())
        self.assertTrue(self.ss.WORKER_PORT_RANGE[0] <= got <= self.ss.WORKER_PORT_RANGE[1])


# ==================== _compute_task_timeout ====================

class TestComputeTaskTimeout(unittest.TestCase):
    """P1-9：audiocpp 家族超时表。外层预算必须 ≥ 内层 ClientTimeout。"""

    def _make_task(self, model, batch_count=1):
        from backend.task_queue import TaskRecord
        return TaskRecord(task_id="t", user_id="u", model=model, mode="tts",
                          text="x", params={"batch_count": batch_count})

    def setUp(self):
        from backend import task_queue
        self.tq = task_queue.TaskQueue.__new__(task_queue.TaskQueue)

    def test_audiocpp_speech_batch_budget(self):
        # speech 家族内层 ClientTimeout=1200s；批量 1 条外层须 ≥ 1200
        t = self._make_task("audiocpp_glm", batch_count=1)
        self.assertGreaterEqual(self.tq._compute_task_timeout(t), 1200)

    def test_audiocpp_music_batch_budget(self):
        # tasks/run 家族（音乐/音效）内层 1200s，单条 2-5 分钟
        t = self._make_task("audiocpp_acestep", batch_count=1)
        self.assertGreaterEqual(self.tq._compute_task_timeout(t), 1200)

    def test_audiocpp_not_in_generic_dict(self):
        # audiocpp_* 不应再走 30s 兜底（修复前 batch=1 只有 150s）
        t = self._make_task("audiocpp_breeze")
        per = self.tq._TASK_TIMEOUT_PER_UNIT.get("audiocpp_breeze")
        self.assertIsNone(per, "audiocpp key 不应硬编码在通用表里")

    def test_new_engines_have_entries(self):
        for m in ("breeze", "mingtts", "drama3"):
            self.assertIn(m, self.tq._TASK_TIMEOUT_PER_UNIT,
                          f"{m} 缺超时表条目，会走 30s 兜底")

    def test_batch_scaling(self):
        t1 = self._make_task("fcosyvoice", batch_count=1)
        t8 = self._make_task("fcosyvoice", batch_count=8)
        # 240s/条 → 8 条 = 120 + 1920 = 2040s
        self.assertEqual(self.tq._compute_task_timeout(t8),
                         self.tq._TASK_TIMEOUT_BASE + 8 * 240)
        self.assertGreater(self.tq._compute_task_timeout(t8),
                           self.tq._compute_task_timeout(t1))

    def test_batch_count_floor(self):
        t0 = self._make_task("voxcpm", batch_count=0)
        t1 = self._make_task("voxcpm", batch_count=1)
        self.assertEqual(self.tq._compute_task_timeout(t0),
                         self.tq._compute_task_timeout(t1))


# ==================== pick_free_gpu ====================

class TestPickFreeGPU(unittest.TestCase):
    """邻居惩罚：预测余量 = 空闲 − 邻居数 × 预留。"""

    def setUp(self):
        from backend.core import gpu_picker
        self.gp = gpu_picker

    def _pick(self, free, neighbors, needed=1000, candidates=(0, 1)):
        with mock.patch.object(self.gp, "query_free_mb", return_value=(free, neighbors)):
            return self.gp.pick_free_gpu("test_svc", needed, list(candidates))

    def test_prefers_fewer_neighbors(self):
        """GPU0 瞬时更空但邻居扎堆 → 选邻居少的 GPU1（fishspeech 翻车现场）。"""
        got = self._pick(free={0: 20000, 1: 16000}, neighbors={0: 3, 1: 0})
        self.assertEqual(got, 1)

    def test_hard_threshold_respected(self):
        """邻居惩罚只是排序，不能突破「装得下」硬门槛。"""
        got = self._pick(free={0: 500, 1: 20000}, neighbors={0: 0, 1: 3}, needed=1000)
        self.assertEqual(got, 1)

    def test_exclude_failed_gpus(self):
        """OOM 重试时排除已失败卡。"""
        got = self._pick(free={0: 20000, 1: 20000}, neighbors={0: 0, 1: 0},
                         candidates=(0, 1))
        with mock.patch.object(self.gp, "query_free_mb",
                               return_value=({0: 20000, 1: 20000}, {0: 0, 1: 0})):
            got2 = self.gp.pick_free_gpu("test_svc", 1000, [0, 1], exclude={got})
        self.assertNotEqual(got, got2)

    def test_none_when_nothing_fits(self):
        got = self._pick(free={0: 100, 1: 200}, neighbors={}, needed=1000)
        self.assertIsNone(got)

    def test_fallback_on_query_failure(self):
        """nvidia-smi 失败（free 为空）回退候选首卡，不能崩。"""
        with mock.patch.object(self.gp, "query_free_mb", return_value=({}, {})):
            got = self.gp.pick_free_gpu("test_svc", 1000, [5, 7])
        self.assertEqual(got, 5)

    def test_missing_neighbors_treated_as_zero(self):
        """邻居信息缺失退回纯空闲量排序（行为等同旧版）。"""
        got = self._pick(free={0: 20000, 1: 16000}, neighbors={})
        self.assertEqual(got, 0)


if __name__ == "__main__":
    unittest.main()
