#!/usr/bin/env python3
"""audio.cpp 29 引擎全量冒烟测试（走主服务 /tasks/submit 完整用户链路）。

背景（2026-11-14）：XTTS v2 被发现输出内容乱码（上游缺陷，已前端下架）。
为排查其他 CPP 方案是否存在同类问题，对全部 audiocpp 引擎做一轮内容级冒烟：
提交克隆任务 → 轮询 → ASR 相似度判定（后端已有内容校验，乱码会报
AUDIO_VERIFY_FAILED）。结果汇总打印，供人工复核音频。

用法：.venv/bin/python scripts/smoke_test_audiocpp.py [--only k1,k2]
"""
import argparse
import json
import ssl
import time
import urllib.request
import urllib.parse
import uuid

BASE = "https://localhost:8006"
USERNAME = "zhouchenghao@tp-link.com.cn"
PASSWORD = None  # 从环境变量读，避免硬编码；见运行说明
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

TEXT = "你好，这是引擎冒烟测试，验证语音内容是否正确。"
SPEAKER = "spk_1778225851495"  # 男声1（带参考文字稿）

# engine_key -> (mode, 备注)。mode 与前端引擎页模式一致（克隆优先）。
ENGINES = {
    "audiocpp_firered3":    ("voice_clone", ""),
    "audiocpp_ming3":       ("voice_clone", "已知坑：男声长数字可能空音频"),
    "audiocpp_qwen3":       ("voice_design", "voicedesign 变体，无克隆——用音色设计"),
    "audiocpp_voxcpm2":     ("voice_clone", ""),
    "audiocpp_cosyvoice3":  ("voice_clone", ""),
    "audiocpp_breeze":      ("voice_clone", ""),
    "audiocpp_dots":        ("voice_clone", ""),
    "audiocpp_fish":        ("voice_clone", "需 reference_text（后端自动注入）"),
    "audiocpp_auk":         ("voice_clone", "模板后端自动拼"),
    "audiocpp_voxcpm1":     ("voice_clone", ""),
    "audiocpp_audio8":      ("voice_clone", ""),
    "audiocpp_confucius4":  ("voice_clone", ""),
    "audiocpp_firered":     ("voice_clone", "FireRedAudio；编辑模式不走此冒烟"),
    "audiocpp_drama3":      ("voice_clone", ""),
    "audiocpp_glm":         ("voice_clone", ""),
    "audiocpp_higgs":       ("voice_clone", ""),
    "audiocpp_indextts2":   ("voice_clone", ""),
    "audiocpp_kitten2":     ("voice_clone", ""),
    "audiocpp_magpie":      ("voice_clone", ""),
    "audiocpp_mosslocal":   ("voice_clone", ""),
    "audiocpp_mossnano":    ("voice_clone", ""),
    "audiocpp_mossttsd":    ("voice_clone", ""),
    "audiocpp_mossvgen":    ("voice_design", "音色铸造需 instruct"),
    "audiocpp_omnivoice":   ("voice_clone", ""),
    "audiocpp_outetts":     ("voice_clone", ""),
    "audiocpp_vibevoice":   ("voice_clone", "文本须 Speaker 1: 前缀——这里适配"),
    "audiocpp_xtts2":       ("voice_clone", "已下架——跑一遍留档确认乱码"),
    "audiocpp_pilot":       ("voice_clone", "我们移植的，已验证过——对照组"),
    # ---- v0.9.7 新增（2026-12-04） ----
    "audiocpp_voxmel":      ("voice_clone", "需逐字参考稿"),
    "audiocpp_m5":          ("voice_clone", "需准确转录"),
    "audiocpp_tinyvoca":    ("builtin_voice", "仅英文——英文文本覆盖"),
    "audiocpp_kitten2mini": ("builtin_voice", "内置音色版 Kitten2Mini"),
}
# qwen3 需要 instruct 字段（voice_design）；mossvgen 需要 instruct
INSTRUCT_OVERRIDES = {
    "audiocpp_qwen3": "一位沉稳的中文男声播音员",
    "audiocpp_mossvgen": "中年男声，低沉浑厚",
}
TEXT_OVERRIDES = {
    "audiocpp_vibevoice": "Speaker 1: 你好，这是引擎冒烟测试，验证语音内容是否正确。",
    # 仅英文引擎（ASR 校验对英文文本同样生效）
    "audiocpp_tinyvoca": "Hello, this is an engine smoke test.",
    "audiocpp_kitten2mini": "Hello, this is an engine smoke test.",
}


def http(method, path, data=None, headers=None, form=None):
    url = BASE + path
    body = None
    hdrs = dict(headers or {})
    if form is not None:
        boundary = uuid.uuid4().hex
        body = b""
        for k, v in form.items():
            if isinstance(v, str):
                v = v.encode()
            body += (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
            ).encode() + v + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        hdrs["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif data is not None:
        body = json.dumps(data).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    with urllib.request.urlopen(req, context=CTX, timeout=30) as resp:
        return json.loads(resp.read())


def login():
    global PASSWORD
    import os
    PASSWORD = os.environ["SMOKE_PASSWORD"]
    form = {"username": USERNAME, "password": PASSWORD}
    # form-urlencoded（CAS 登录用 OAuth2PasswordRequestForm，也支持 multipart；用简单 urlencode）
    url = BASE + "/auth/login"
    data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, context=CTX, timeout=30) as resp:
        d = json.loads(resp.read())
    return d["access_token"]


def smoke_one(token, engine, mode, note):
    auth = {"Authorization": f"Bearer {token}"}
    text = TEXT_OVERRIDES.get(engine, TEXT)
    form = {
        "model": engine, "mode": mode, "text": text,
        "speaker_id": SPEAKER, "batch_count": "1",
    }
    if engine in INSTRUCT_OVERRIDES:
        form["instruct"] = INSTRUCT_OVERRIDES[engine]
        # voice_design 模式不需要说话人
        if mode == "voice_design":
            form.pop("speaker_id", None)
    t0 = time.time()
    try:
        r = http("POST", "/tasks/submit", form=form, headers=auth)
    except Exception as e:
        return {"engine": engine, "result": "SUBMIT_FAIL", "detail": str(e)[:200],
                "sec": round(time.time() - t0, 1), "note": note}
    task_id = r.get("task_id")
    if not task_id:
        return {"engine": engine, "result": "SUBMIT_FAIL", "detail": json.dumps(r)[:200],
                "sec": round(time.time() - t0, 1), "note": note}
    # 轮询（懒加载大模型最长 ~90s + 生成，上限 6 分钟）
    deadline = time.time() + 360
    while time.time() < deadline:
        try:
            s = http("GET", f"/tasks/{task_id}/status", headers=auth)
        except Exception as e:
            time.sleep(5)
            continue
        st = s.get("status")
        if st in ("completed", "failed"):
            dur = round(time.time() - t0, 1)
            if st == "completed":
                return {"engine": engine, "result": "PASS", "sec": dur,
                        "url": s.get("audio_url"), "note": note}
            return {"engine": engine, "result": "FAIL",
                    "code": s.get("error_code") or "",
                    "detail": (s.get("error_message") or "")[:160],
                    "sec": dur, "note": note}
        time.sleep(6)
    return {"engine": engine, "result": "TIMEOUT", "sec": 360, "note": note}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=None, help="逗号分隔 engine_key 列表")
    args = ap.parse_args()
    token = login()
    print(f"登录成功，共 {len(ENGINES)} 个引擎待冒烟\n", flush=True)
    targets = ENGINES
    if args.only:
        keys = [k.strip() for k in args.only.split(",")]
        targets = {k: ENGINES[k] for k in keys if k in ENGINES}
    results = []
    for engine, (mode, note) in targets.items():
        print(f">> {engine} ({mode}) ...", flush=True)
        r = smoke_one(token, engine, mode, note)
        results.append(r)
        mark = {"PASS": "✅", "FAIL": "❌"}.get(r["result"], "⚠️")
        print(f"   {mark} {r['result']} {r['sec']}s "
              f"{r.get('code', '')} {r.get('detail', '')}", flush=True)
    print("\n" + "=" * 70)
    print("冒烟汇总（后端内容校验会把乱码判为 AUDIO_VERIFY_FAILED）")
    print("=" * 70)
    for r in results:
        mark = {"PASS": "✅", "FAIL": "❌"}.get(r["result"], "⚠️")
        line = f"{mark} {r['engine']:24s} {r['result']:8s} {r['sec']:6.1f}s"
        if r.get("code"):
            line += f" [{r['code']}]"
        if r.get("detail"):
            line += f" {r['detail']}"
        print(line)
    n_pass = sum(1 for r in results if r["result"] == "PASS")
    n_fail = sum(1 for r in results if r["result"] == "FAIL")
    print(f"\n共 {len(results)}：PASS {n_pass} / FAIL {n_fail} / 其他 {len(results)-n_pass-n_fail}")


if __name__ == "__main__":
    main()
