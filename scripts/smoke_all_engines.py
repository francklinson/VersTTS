#!/usr/bin/env python3
"""
全引擎端到端冒烟测试
====================
对每个可用引擎走一遍真实生产链路：
    /tasks/submit → 任务队列 → 微服务生成 → 轮询终态 → 音频落地校验

与 scripts/test_*.py（直连各微服务、只验 success:true）的区别：
  1. 走主服务任务队列（与前端单条生成完全同链路）
  2. 验证升级为"音频真实可用"：audio_url 可下载、大小达标、WAV 头合法、时长合理
  3. 覆盖批量抽卡链路（batch_count>1 → batch_results 数组逐条校验）
  4. 统一报告 + 非零退出码，可挂到发布前检查

用法（需主服务与目标微服务已启动、GPU 就绪）：
    VT_USER='xxx@tp-link.com.cn' VT_PASS='***' \
        .venv/bin/python scripts/smoke_all_engines.py
    # 可选: --engine voxcpm,breeze  只测指定引擎
    #       --skip-batch            跳过批量链路
    #       --timeout 900           单任务超时（默认 900s，含懒加载）
产物：scripts/smoke_results/ 下每条音频 + JSON 结果 + 控制台报告
"""

import argparse
import json
import mimetypes
import os
import ssl
import sys
import time
import urllib.parse
import urllib.request
import uuid
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "scripts", "smoke_results")

# ============ 服务配置（与 tts_leaderboard.py 一致） ============
VT_BASE = os.environ.get("VT_BASE", "https://127.0.0.1:8006")
VT_USER = os.environ.get("VT_USER")
VT_PASS = os.environ.get("VT_PASS")

_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE

# 克隆赛道统一音色（天梯榜同款，说话人库已有、带参考文本）
CLONE_SPEAKER = "spk_1778305781996"  # 女声1
VOICE_DESC = "用标准普通话女声朗读，音色温柔亲切，语速适中，语气自然平和"
VOICE_DESC_TAGS = "女,青年,中音调"  # OmniVoice 标签词表

SMOKE_TEXT = "今天天气真不错，我们一起去公园散步吧。"
MIN_BYTES = 1024          # 音频文件最小字节数（<1KB 视为损坏/空文件）
MIN_DURATION = 1.0        # 合成音频最小时长（秒）

# ============ 用例注册表 ============
# 每条用例 = 一个引擎的一个模式（生产链路真实参数）。
# skip: 该环境无权重/未实现时的跳过原因；need_speaker: 克隆类需要参考音频
# batch: 纳入批量抽卡测试的模式（与 frontend-vue engines.batchModes 核对）
CASES = [
    # ---- 标准 TTS 引擎（Vue 配置驱动页） ----
    {"engine": "voxcpm", "mode": "base", "batch": True},
    {"engine": "voxcpm", "mode": "voice_design", "extra": {"voice_design_prompt": VOICE_DESC}},
    {"engine": "voxcpm", "mode": "clone", "need_speaker": True, "batch": True},
    {"engine": "qwen3tts", "mode": "custom_voice", "extra": {"speaker": "vivian"}, "batch": True},
    {"engine": "qwen3tts", "mode": "voice_clone", "need_speaker": True, "batch": True},
    {"engine": "omnivoice", "mode": "voice_design", "extra": {"voice_design_prompt": VOICE_DESC_TAGS}, "batch": True},
    {"engine": "omnivoice", "mode": "voice_clone", "need_speaker": True, "batch": True},
    {"engine": "cosyvoice", "mode": "zero_shot", "need_speaker": True, "batch": True},
    {"engine": "cosyvoice", "mode": "instruct", "need_speaker": True,
     "extra": {"instruct_text": VOICE_DESC}, "batch": True},
    {"engine": "pilottts", "mode": "voice_clone", "need_speaker": True, "batch": True},
    {"engine": "pilottts", "mode": "emotion", "need_speaker": True, "extra": {"emotion": "happy"}},
    {"engine": "pilottts", "mode": "paralanguage", "need_speaker": True},
    {"engine": "pilottts", "mode": "dialect", "need_speaker": True, "extra": {"language": "zh-shanghai"}},
    {"engine": "gptsovits", "mode": "clone", "need_speaker": True, "batch": True},
    {"engine": "dotstts", "mode": "tts", "batch": True},
    {"engine": "dotstts", "mode": "voice_clone", "need_speaker": True, "batch": True},
    {"engine": "dotstts", "mode": "instruct", "extra": {"instruct_text": VOICE_DESC}, "batch": True},
    {"engine": "fishspeech", "mode": "voice_clone", "need_speaker": True, "batch": True},
    {"engine": "indextts", "mode": "free", "need_speaker": True, "batch": True},
    {"engine": "indextts", "mode": "controlled", "need_speaker": True,
     "extra": {"emotion_text": "开心地"}, "batch": True},
    {"engine": "fireredtts3", "mode": "voice_design", "extra": {"voice_design_prompt": VOICE_DESC}, "batch": True},
    {"engine": "fireredtts3", "mode": "clone", "need_speaker": True, "batch": True},
    {"engine": "breeze", "mode": "tts_plain", "batch": True},
    {"engine": "breeze", "mode": "voice_design", "extra": {"voice_design_prompt": VOICE_DESC}, "batch": True},
    {"engine": "breeze", "mode": "voice_clone", "need_speaker": True, "batch": True},
    {"engine": "fcosyvoice", "mode": "voice_clone", "need_speaker": True, "batch": True},
    # ---- 特殊视图引擎 ----
    {"engine": "auk", "mode": "instruct_tts",
     "extra": {"instruction_params": json.dumps({"voice_description": VOICE_DESC, "text": SMOKE_TEXT}, ensure_ascii=False)}},
    {"engine": "dasheng", "mode": "generate",
     "text_override": "<|caption|>轻松愉快的公园环境音，鸟鸣，微风，脚步声<|start|>"},
    # yue 用 cot=off（跳过思维链）+ 短歌词，生成压到冒烟可接受时长
    {"engine": "yue", "mode": "off", "text_override": "[verse]\n清晨的阳光真美好\n鸟儿在枝头歌唱",
     "extra": {"style": "轻快的流行歌曲，女声，钢琴伴奏"}},
    # ---- VC 类（需要 source 音频上传，单独链路） ----
    {"engine": "seedvc", "mode": "convert", "skip": "VC 类需先上传 source/target 双音频，链路不同，由 smoke_seedvc.py 覆盖"},
    {"engine": "meanvc", "mode": "convert", "skip": "同上，由 smoke_meanvc.py 覆盖"},
    {"engine": "vevo", "mode": "convert", "skip": "同上，由 smoke_vevo.py 覆盖"},
    {"engine": "sovits", "mode": "convert", "skip": "SVC 推理需模型绑定说话人，由人工验收"},
    # ---- 未实现（无权重，不注册前端入口） ----
    {"engine": "chattts", "mode": "base", "skip": "未实现（无模型权重）"},
    {"engine": "openvoice", "mode": "base", "skip": "未实现（无模型权重）"},
    {"engine": "f5tts", "mode": "base", "skip": "未实现（无模型权重）"},
    {"engine": "fireredtts", "mode": "base", "skip": "FireRedTTS2 权重缺失，预期失败，不冒烟"},
]


# ============ HTTP 基础（复用 tts_leaderboard.py 的实现） ============
def _http(method, url, data=None, headers=None, timeout=30):
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx) as resp:
        body = resp.read()
    try:
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"_raw": body[:500].decode("utf-8", "replace")}


def _http_multipart(url, fields, headers, timeout=120):
    boundary = "SM" + uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode()
            + str(v).encode("utf-8")
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    h = dict(headers)
    h["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(url, data=body, method="POST")
    for k, v in h.items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx) as resp:
        return json.loads(resp.read())


_TOKEN = None


def auth_header():
    global _TOKEN
    if _TOKEN is None:
        if not VT_USER or not VT_PASS:
            print("错误: 请通过环境变量 VT_USER / VT_PASS 提供登录账号与密码", file=sys.stderr)
            sys.exit(1)
        body = urllib.parse.urlencode({"username": VT_USER, "password": VT_PASS}).encode()
        _TOKEN = _http(
            "POST", f"{VT_BASE}/auth/login", data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )["access_token"]
    return {"Authorization": f"Bearer {_TOKEN}"}


# ============ 链路动作 ============
def submit(case):
    """提交单条任务到队列（前端同款链路），返回 task_id"""
    fields = {"model": case["engine"], "mode": case["mode"],
              "text": case.get("text_override", SMOKE_TEXT)}
    if case.get("need_speaker"):
        fields["speaker_id"] = CLONE_SPEAKER
    fields.update(case.get("extra", {}))
    r = _http_multipart(f"{VT_BASE}/tasks/submit", fields, auth_header())
    if not r.get("success"):
        raise RuntimeError(f"提交失败: {r}")
    return r["task_id"]


def submit_batch(case, count=2):
    """提交批量抽卡任务（/tts/batch/generate），返回 task_id"""
    # 字段名与前端 EngineView 一致用 batch_count（后端同时兼容旧名 count）
    fields = {"model": case["engine"], "mode": case["mode"],
              "text": case.get("text_override", SMOKE_TEXT), "batch_count": str(count)}
    if case.get("need_speaker"):
        fields["speaker_id"] = CLONE_SPEAKER
    fields.update(case.get("extra", {}))
    r = _http_multipart(f"{VT_BASE}/tts/batch/generate", fields, auth_header())
    if not r.get("success"):
        raise RuntimeError(f"批量提交失败: {r}")
    return r["task_id"]


def wait_task(task_id, timeout):
    """轮询到终态，返回完整任务状态 dict"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = _http("GET", f"{VT_BASE}/tasks/{task_id}/status", headers=auth_header())
        if r.get("status") in ("completed", "failed", "cancelled"):
            return r
        time.sleep(3)
    return {"status": "timeout"}


def download_audio(audio_url, dest):
    url = f"{VT_BASE}{urllib.parse.quote(audio_url)}"
    req = urllib.request.Request(url, headers=auth_header())
    with urllib.request.urlopen(req, timeout=120, context=_ssl_ctx) as resp:
        data = resp.read()
    with open(dest, "wb") as f:
        f.write(data)
    return dest


# ============ 音频落地校验 ============
def verify_audio(path):
    """三重校验：大小 → WAV 头 → 时长。返回 (ok, detail)"""
    size = os.path.getsize(path)
    if size < MIN_BYTES:
        return False, f"文件过小: {size}B < {MIN_BYTES}B"
    with open(path, "rb") as f:
        header = f.read(12)
    if header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        try:
            with wave.open(path, "rb") as w:
                dur = w.getnframes() / w.getframerate()
            if dur < MIN_DURATION:
                return False, f"WAV 时长过短: {dur:.2f}s < {MIN_DURATION}s"
            return True, f"WAV {dur:.2f}s / {size}B / {w.getframerate()}Hz"
        except wave.Error as e:
            return False, f"WAV 头合法但解析失败: {e}"
    # 非 WAV（mp3 等）：只验大小，头 4 字节给出格式线索
    return True, f"非WAV格式(header={header[:4]!r}) {size}B，仅验大小"


def run_case(case, batch_mode=False, timeout=900):
    """跑一条用例。返回结果 dict"""
    label = f"{case['engine']}/{case['mode']}" + (" [批量]" if batch_mode else "")
    result = {"engine": case["engine"], "mode": case["mode"], "batch": batch_mode, "label": label}

    t0 = time.time()
    try:
        if batch_mode:
            task_id = submit_batch(case)
        else:
            task_id = submit(case)
        result["task_id"] = task_id

        task = wait_task(task_id, timeout)
        result["status"] = task.get("status")
        result["elapsed"] = round(time.time() - t0, 1)
        result["error_message"] = task.get("error_message")

        if task.get("status") != "completed":
            result["ok"] = False
            result["detail"] = f"终态={task.get('status')} err={task.get('error_message')}"
            return result

        audio_url = task.get("audio_url")
        if not audio_url:
            result["ok"] = False
            result["detail"] = "completed 但无 audio_url"
            return result

        # 单条：直接验 audio_url；批量：audio_url 是 ZIP，逐条验 batch_results
        if batch_mode:
            entries = task.get("batch_results") or []
            # 抽卡模式的内容校验会剔除坏采样（如 GPT-SoVITS 偶发早停产近空音频），
            # count=2 时可能只剩 1 条——这是设计内的质量过滤，≥1 条即算链路通过
            if len(entries) < 1:
                result["ok"] = False
                result["detail"] = f"batch_results 为空: 全部 {task.get('batch_total', '?')} 条被剔除或生成失败"
                return result
            details = []
            for i, ent in enumerate(entries):
                url = ent.get("url") or ent.get("audio_url")
                if not url:
                    result["ok"] = False
                    result["detail"] = f"batch_results[{i}] 无 url 字段: {ent}"
                    return result
                dest = os.path.join(OUT_DIR, f"{case['engine']}_{case['mode']}_batch_{i}.wav")
                download_audio(url, dest)
                ok, detail = verify_audio(dest)
                if not ok:
                    result["ok"] = False
                    result["detail"] = f"batch_results[{i}] {detail}"
                    return result
                details.append(detail)
            # ZIP 本身也应可下载
            zip_dest = os.path.join(OUT_DIR, f"{case['engine']}_{case['mode']}_batch.zip")
            download_audio(audio_url, zip_dest)
            zsize = os.path.getsize(zip_dest)
            if zsize < MIN_BYTES:
                result["ok"] = False
                result["detail"] = f"批量 ZIP 过小: {zsize}B"
                return result
            result["ok"] = True
            _total = task.get("batch_total") or 2
            _kept = f"{len(entries)}/{_total} 条保留" if len(entries) < _total else f"{len(entries)} 条全部通过"
            result["detail"] = f"{_kept} + ZIP {zsize}B"
        else:
            dest = os.path.join(OUT_DIR, f"{case['engine']}_{case['mode']}.wav")
            download_audio(audio_url, dest)
            ok, detail = verify_audio(dest)
            result["ok"] = ok
            result["detail"] = detail
        return result

    except Exception as e:
        result["ok"] = False
        result["detail"] = f"异常: {e}"
        result["elapsed"] = round(time.time() - t0, 1)
        return result


def main():
    parser = argparse.ArgumentParser(description="VersTTS 全引擎端到端冒烟测试")
    parser.add_argument("--engine", help="只测指定引擎（逗号分隔），如 voxcpm,breeze")
    parser.add_argument("--skip-batch", action="store_true", help="跳过批量抽卡链路")
    parser.add_argument("--timeout", type=int, default=900, help="单任务超时秒数（默认900，含懒加载）")
    args = parser.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)

    # 服务可用性预检
    try:
        health = _http("GET", f"{VT_BASE}/health", headers=auth_header())
        print(f"服务健康: status={health.get('status')}  CUDA={health.get('cuda_available')}")
    except Exception as e:
        print(f"❌ 主服务不可用（{VT_BASE}）: {e}", file=sys.stderr)
        sys.exit(2)

    selected = CASES
    if args.engine:
        keys = {s.strip() for s in args.engine.split(",")}
        selected = [c for c in CASES if c["engine"] in keys]
        missing = keys - {c["engine"] for c in selected}
        if missing:
            print(f"⚠️  未知的引擎: {missing}", file=sys.stderr)

    results = []
    print(f"\n{'=' * 78}\n  全引擎冒烟测试（单条 {len([c for c in selected if not c.get('skip')])} 条用例"
          f"{' + 批量' if not args.skip_batch else ''}）\n{'=' * 78}")

    for case in selected:
        if case.get("skip"):
            print(f"  ⏭️  跳过 {case['engine']}/{case['mode']}: {case['skip']}")
            results.append({"engine": case["engine"], "mode": case["mode"], "ok": None,
                            "detail": f"跳过: {case['skip']}"})
            continue

        # 单条链路
        r = run_case(case, batch_mode=False, timeout=args.timeout)
        mark = "✅" if r["ok"] else "❌"
        print(f"  {mark} {r['label']:32s} {r.get('detail', '')}  ({r.get('elapsed', '?')}s)")
        results.append(r)

        # 批量链路（该模式支持抽卡时）
        if not args.skip_batch and case.get("batch"):
            rb = run_case(case, batch_mode=True, timeout=args.timeout)
            mark = "✅" if rb["ok"] else "❌"
            print(f"  {mark} {rb['label']:32s} {rb.get('detail', '')}  ({rb.get('elapsed', '?')}s)")
            results.append(rb)

    # 汇总
    passed = [r for r in results if r.get("ok")]
    failed = [r for r in results if r.get("ok") is False]
    skipped = [r for r in results if r.get("ok") is None]

    print(f"\n{'=' * 78}")
    print(f"  通过 {len(passed)} | 失败 {len(failed)} | 跳过 {len(skipped)}")
    for r in failed:
        print(f"  ❌ {r.get('label', r['engine'] + '/' + r['mode'])}: {r.get('detail')}")
    print(f"  产物目录: {OUT_DIR}")

    report = {
        "ran_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "base_url": VT_BASE,
        "summary": {"passed": len(passed), "failed": len(failed), "skipped": len(skipped)},
        "results": results,
    }
    with open(os.path.join(OUT_DIR, "smoke_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
