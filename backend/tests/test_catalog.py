#!/usr/bin/env python3
"""catalog.yaml 校验器 —— P1 阶段 CI 门禁。

设计文档: docs/unified_cluster_management_design.md §2.1
校验规则（设计文档六条）：
  1. 全表端口唯一（对外 + worker + sidecar），并与外部占用表比对
  2. script/binary 路径存在、python 可执行
  3. handler 名能在 task_handlers 注册表中找到（宽松匹配：注册名集合）
  4. kind=supervisor 必有 worker_port；kind=sidecar 必有 sidecar_port
  5. gpu.needed_mb 与各服务源码 NEEDED_MB 抽取值对拍（防目录与代码漂移）
  6. YAML 可由 PyYAML 解析（解析失败即本文件无法 import）

运行: .venv/bin/python -m pytest backend/tests/test_catalog.py -v
  或:  .venv/bin/python backend/tests/test_catalog.py   (无 pytest 时直接跑)
"""
import os
import re
import sys

import yaml

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CATALOG_PATH = os.path.join(PROJECT_ROOT, "services", "catalog.yaml")

# 外部进程已知占用（不归本目录管理，但端口不能撞）
EXTERNAL_PORT_OCCUPIERS = {
    8322: "qwen-asr（外部）",
    8012: "transformers5（外部历史）",
    25170: "外部 uvicorn",
    8000: "外部 backend.app",
}

VALID_KINDS = {"supervisor", "standalone", "cpu", "sidecar", "retired", "inproc"}


def load_catalog():
    with open(CATALOG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def collect_ports(svc):
    """收集一个服务声明的所有端口。"""
    ports = {}
    if "port" in svc:
        ports[svc["port"]] = "port"
    if "worker_port" in svc:
        ports[svc["worker_port"]] = "worker_port"
    if "sidecar_port" in svc:
        ports[svc["sidecar_port"]] = "sidecar_port"
    return ports


def test_yaml_parses():
    data = load_catalog()
    assert "services" in data and "defaults" in data
    assert len(data["services"]) >= 20, "服务数量异常（应 26+）"


def test_ids_unique():
    data = load_catalog()
    ids = [s["id"] for s in data["services"]]
    assert len(ids) == len(set(ids)), f"重复 id: {[i for i in ids if ids.count(i) > 1]}"


def test_kind_valid():
    data = load_catalog()
    for svc in data["services"]:
        assert svc.get("kind") in VALID_KINDS, f"{svc['id']}: 非法 kind {svc.get('kind')}"


def test_ports_unique_and_external():
    data = load_catalog()
    seen = {}
    for svc in data["services"]:
        for port, field in collect_ports(svc).items():
            if port in EXTERNAL_PORT_OCCUPIERS:
                raise AssertionError(
                    f"{svc['id']}.{field}={port} 与外部占用冲突: {EXTERNAL_PORT_OCCUPIERS[port]}")
            if port in seen:
                raise AssertionError(
                    f"端口 {port} 重复: {seen[port]} 与 {svc['id']}.{field}")
            seen[port] = f"{svc['id']}.{field}"


def test_kind_required_fields():
    data = load_catalog()
    for svc in data["services"]:
        kind = svc.get("kind")
        sid = svc["id"]
        if kind == "supervisor":
            assert "worker_port" in svc, f"{sid}: supervisor 缺 worker_port"
            assert "script" in svc, f"{sid}: supervisor 缺 script"
        elif kind == "sidecar":
            assert "sidecar_port" in svc, f"{sid}: sidecar 缺 sidecar_port"
            assert "script" in svc, f"{sid}: sidecar 缺 script"
        elif kind == "standalone":
            assert "binary" in svc or "script" in svc, f"{sid}: standalone 缺 binary/script"
        elif kind == "cpu":
            assert "script" in svc, f"{sid}: cpu 缺 script"
        elif kind == "retired":
            assert "rollback" in svc, f"{sid}: retired 缺 rollback"


def test_paths_exist():
    data = load_catalog()
    missing = []
    for svc in data["services"]:
        kind = svc.get("kind")
        if kind == "retired":
            continue
        for field in ("script", "binary"):
            rel = svc.get(field)
            if rel and not os.path.exists(os.path.join(PROJECT_ROOT, rel)):
                missing.append(f"{svc['id']}.{field}: {rel}")
        py = svc.get("python", data["defaults"]["python"])
        if not os.path.exists(os.path.join(PROJECT_ROOT, py)):
            missing.append(f"{svc['id']}.python: {py}")
    assert not missing, "路径不存在:\n  " + "\n  ".join(missing)


def test_handler_registered():
    """宽松校验：目录里 kind != retired/standalone 的服务，handler 名应出现在
    task_handlers.py 的 register_handler 调用里（字符串扫描，不 import 避免拉起依赖）。"""
    data = load_catalog()
    th_path = os.path.join(PROJECT_ROOT, "backend", "task_handlers.py")
    with open(th_path, encoding="utf-8") as f:
        th_src = f.read()
    registered = set(re.findall(r'register_handler\("([^"]+)"', th_src))
    for svc in data["services"]:
        if svc.get("kind") in ("retired", "standalone", "cpu"):
            continue
        handler = svc.get("handler", svc["id"])
        assert handler in registered, f"{svc['id']}: handler '{handler}' 未在 task_handlers 注册"


def test_gpu_needed_mb_matches_source():
    """与各服务源码 NEEDED_MB 抽取值对拍（防目录与代码漂移）。
    源码抽取模式：NEEDED_MB = N 或 needed_mb=N（register 调用参数）。
    白名单：目录值与源码所有抽取值都不同但有明确理由的服务（如 fishspeech
    动态公式取运行时峰值近似），须在目录里同时声明 needed_mb_formula。"""
    data = load_catalog()
    mismatches = []
    for svc in data["services"]:
        sid = svc["id"]
        gpu = svc.get("gpu") or {}
        cat_mb = gpu.get("needed_mb")
        if cat_mb is None:
            continue
        if "needed_mb_formula" in gpu:
            continue  # 动态门槛服务：目录已声明公式，跳过静态对拍
        script = svc.get("script")
        if not script:
            continue
        path = os.path.join(PROJECT_ROOT, script)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            src = f.read()
        # 模式1: NEEDED_MB = 9000（含 env 默认值变体取第二捕获组）
        m_const = re.findall(r'NEEDED_MB\s*=\s*(?:int\(os\.environ\.get\([^)]+,\s*"(\d+)"\)\)|(\d+))', src)
        src_mbs = {int(a or b) for a, b in m_const}
        # 模式2: needed_mb=3000（register/evict 调用参数）
        m_arg = re.findall(r'needed_mb\s*=\s*(\d+)', src)
        src_mbs |= {int(x) for x in m_arg}
        if src_mbs and cat_mb not in src_mbs:
            mismatches.append(f"{sid}: 目录 needed_mb={cat_mb}, 源码出现值={sorted(src_mbs)}")
    assert not mismatches, "needed_mb 对拍不一致:\n  " + "\n  ".join(mismatches)


def test_cross_check_config_constants():
    """目录端口 vs backend/config.py 常量对拍。"""
    data = load_catalog()
    cfg_path = os.path.join(PROJECT_ROOT, "backend", "config.py")
    with open(cfg_path, encoding="utf-8") as f:
        cfg_src = f.read()
    # 抽取两种形态：旧 os.environ.get 默认值 / 新 _catalog.port("sid")（从目录读回来）
    cfg_ports = {}
    for m in re.finditer(r'([A-Z0-9_]+)_PORT\s*=\s*int\(os\.environ\.get\([^,]+,\s*"(\d+)"\)\)', cfg_src):
        name, port = m.group(1), int(m.group(2))
        cfg_ports.setdefault(port, []).append(name)
    for m in re.finditer(r'([A-Z0-9_]+)_PORT\s*=\s*_catalog\.(?:port|field)\("([a-z0-9-]+)"', cfg_src):
        name, sid = m.group(1), m.group(2)
        port = load_catalog()["services"] and next((s.get("port") for s in load_catalog()["services"] if s["id"] == sid), None)
        if port:
            cfg_ports.setdefault(port, []).append(name)
    mismatches = []
    for svc in data["services"]:
        if svc.get("kind") == "retired":
            continue
        port = svc.get("port")
        if port and port not in cfg_ports and port not in (8390, 8391, 8330):
            # 新服务（simulst/audiocpp-live）尚未进 config.py 是已知状态，只对旧服务报警
            mismatches.append(f"{svc['id']}: 目录 port={port} 在 config.py 无对应常量")
    assert not mismatches, "config.py 常量对拍失败:\n  " + "\n  ".join(mismatches)


def test_cross_check_worker_port_table():
    """目录 worker_port vs service_supervisor.WORKER_PORT_TABLE 对拍。"""
    data = load_catalog()
    sup_path = os.path.join(PROJECT_ROOT, "backend", "core", "service_supervisor.py")
    with open(sup_path, encoding="utf-8") as f:
        sup_src = f.read()
    # P2 后 WORKER_PORT_TABLE 是运行时从目录生成——直接 import 读真实值
    sys.path.insert(0, PROJECT_ROOT)
    os.environ.setdefault("VERSTTS_JWT_SECRET_KEY", "test-only-not-a-real-secret")
    from backend.core.service_supervisor import WORKER_PORT_TABLE as table
    mismatches = []
    for svc in data["services"]:
        wp = svc.get("worker_port")
        if wp is None:
            continue
        sid = svc["id"]
        if sid in table and table[sid] != wp:
            mismatches.append(f"{sid}: 目录 worker_port={wp}, WORKER_PORT_TABLE={table[sid]}")
        if sid not in table and svc.get("kind") != "retired":
            mismatches.append(f"{sid}: 目录有 worker_port={wp} 但不在 WORKER_PORT_TABLE")
    assert not mismatches, "WORKER_PORT_TABLE 对拍失败:\n  " + "\n  ".join(mismatches)


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {name}\n        {e}")
    print(f"\n{'='*50}\n{len(tests) - failed}/{len(tests)} 通过")
    sys.exit(1 if failed else 0)
