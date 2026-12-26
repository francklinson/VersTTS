#!/usr/bin/env python3
"""audio.cpp VC/音乐/音效 9 引擎冒烟测试（走主服务 /tasks/submit 完整用户链路）。

与 smoke_test_audiocpp.py（TTS 28 引擎）的差异：
- VC 引擎需要源音频（用 outputs 里现成的 wav 或上传端点）
- 音乐/音效生成耗时长（120s 歌要几分钟），超时放宽到 20 分钟
- 输出不校验 ASR 内容（VC 保内容但音色变；音乐/音效无文本基准），
  只校验"返回了非空 WAV 且时长 > 2s"

用法：SMOKE_PASSWORD='...' .venv/bin/python scripts/smoke_test_audiocpp_tasks.py [--only k1,k2]
"""
import argparse
import base64
import json
import os
import ssl
import time
import urllib.request
import urllib.parse
import uuid
import struct

BASE = "https://localhost:8006"
USERNAME = "zhouchenghugo@tp-link.com.cn"
USERNAME = "zhouchenghao@tp-link.com.cn"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

SPEAKER = "spk_1778225851495"  # 男声1
OUTPUTS = "/mnt/test/scripts/VersTTS/VersTTS/outputs"

# engine_key → (mode, 测试说明, 预期最短时长秒)
ENGINES = {
    # ---- VC：源音频 + 目标音色 ----
    "audiocpp_rvc":         ("vc", "RVC 经典人声转换", 1.0),
    "audiocpp_seedvc":      ("vc", "零样本音色转换", 1.0),
    "audiocpp_meanvc2":     ("vc", "MeanVC2 流式转换", 1.0),
    "audiocpp_tonecolorvc": ("vc", "音色色彩转换", 1.0),
    "audiocpp_vevo2":       ("vc", "Vevo2 多路由（默认 vc）", 1.0),
    # ---- MUSIC：短时长生成（冒烟用 15s）----
    "audiocpp_heartmula":   ("music", "tags+lyrics 音乐生成", 10.0),
    "audiocpp_midashenglm": ("music", "中文描述音乐生成", 5.0),
    "audiocpp_acestep":     ("music", "ACE-Step tags+lyrics", 10.0),
    # ---- SFX ----
    "audiocpp_controlfoley": ("sfx", "音效生成", 2.0),
    # ---- SVC（v0.9.7 新增）：源演唱 + 目标音色 ----
    "audiocpp_soulxsvc":    ("svc", "SoulX-Singer 歌声转换", 1.0),
}

TEXTS = {
    "audiocpp_heartmula":   "pop, ballad, chinese, female vocal",
    "audiocpp_midashenglm": "一首轻快的中文流行歌曲，女声，节奏明快",
    "audiocpp_acestep":     "pop, chinese, male vocal",
    "audiocpp_controlfoley": "雨滴打在窗户玻璃上，密集，伴有远处隐约的雷声",
}

LYRICS = {
    "audiocpp_heartmula": "[verse]\n夜色温柔洒下来\n[chorus]\n月光在唱 我们的歌",
    "audiocpp_acestep":   "[verse]\n风吹过山岗\n[chorus]\n唱着我们的歌",
}

EXTRA = {
    "audiocpp_heartmula":   {"duration_sec": "15"},
    "audiocpp_midashenglm": {"duration_sec": "15"},
    "audiocpp_acestep":     {"duration_sec": "15", "language": "zh"},
    "audiocpp_controlfoley": {"duration_sec": "8"},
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
    with urllib.request.urlopen(req, context=CTX, timeout=60) as resp:
        return json.loads(resp.read())


def login():
    password = os.environ["SMOKE_PASSWORD"]
    url = BASE + "/auth/login"
    data = urllib.parse.urlencode(
        {"username": USERNAME, "password": password}).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, context=CTX, timeout=30) as resp:
        return json.loads(resp.read())["access_token"]


def pick_source_audio():
    """找一个现成的输出 wav 作 VC 源音频。"""
    wavs = sorted(
        (os.path.join(OUTPUTS, f) for f in os.listdir(OUTPUTS)
         if f.endswith(".wav")),
        key=os.path.getmtime, reverse=True)
    for w in wavs:
        if os.path.getsize(w) > 100_000:  # >100KB，几秒的音频
            return w
    raise RuntimeError("outputs/ 里没有可用的源音频")


def wav_duration(path):
    with open(path, "rb") as f:
        f.seek(28)
        byte_rate = struct.unpack("<I", f.read(4))[0]
    if not byte_rate:
        return 0
    return round((os.path.getsize(path) - 44) / byte_rate, 2)


def smoke_one(token, engine, mode, min_dur):
    auth = {"Authorization": f"Bearer {token}"}
    form = {"model": engine, "mode": mode, "batch_count": "1"}
    if mode in ("vc", "svc"):
        # svc（歌声转换）与 vc 输入形态相同：源音频 + 目标音色说话人
        src = pick_source_audio()
        form["source_audio"] = src
        form["speaker_id"] = SPEAKER
        form["text"] = f"{'歌声' if mode == 'svc' else '音声'}转换：{os.path.basename(src)}"
        print(f"   源音频: {os.path.basename(src)} ({wav_duration(src)}s)")
    else:
        form["text"] = TEXTS.get(engine, "冒烟测试")
        if engine in LYRICS:
            form["lyrics"] = LYRICS[engine]
        for k, v in EXTRA.get(engine, {}).items():
            form[k] = v
    t0 = time.time()
    try:
        r = http("POST", "/tasks/submit", form=form, headers=auth)
    except Exception as e:
        return {"engine": engine, "result": "SUBMIT_FAIL", "detail": str(e)[:200], "sec": 0}
    task_id = r.get("task_id")
    if not task_id:
        return {"engine": engine, "result": "SUBMIT_FAIL", "detail": json.dumps(r)[:200], "sec": 0}
    deadline = time.time() + 1200  # 20 分钟
    while time.time() < deadline:
        try:
            s = http("GET", f"/tasks/{task_id}/status", headers=auth)
        except Exception:
            time.sleep(10)
            continue
        st = s.get("status")
        if st == "completed":
            dur = round(time.time() - t0, 1)
            path = s.get("audio_file") or os.path.join(OUTPUTS, os.path.basename(s.get("audio_url", "")))
            adur = wav_duration(path) if os.path.exists(path) else 0
            ok = adur >= min_dur
            return {"engine": engine, "result": "PASS" if ok else "FAIL",
                    "sec": dur, "audio_dur": adur,
                    "detail": "" if ok else f"音频时长 {adur}s < 预期 {min_dur}s"}
        if st == "failed":
            return {"engine": engine, "result": "FAIL",
                    "code": s.get("error_code") or "",
                    "detail": (s.get("error_message") or "")[:200],
                    "sec": round(time.time() - t0, 1)}
        time.sleep(10)
    return {"engine": engine, "result": "TIMEOUT", "sec": 1200}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=None)
    args = ap.parse_args()
    token = login()
    print(f"登录成功，共 {len(ENGINES)} 个任务引擎待冒烟\n", flush=True)
    targets = ENGINES
    if args.only:
        keys = [k.strip() for k in args.only.split(",")]
        targets = {k: ENGINES[k] for k in keys if k in ENGINES}
    results = []
    for engine, (mode, note, min_dur) in targets.items():
        print(f">> {engine} ({mode}) {note} ...", flush=True)
        r = smoke_one(token, engine, mode, min_dur)
        results.append(r)
        mark = {"PASS": "✅", "FAIL": "❌"}.get(r["result"], "⚠️")
        extra = f" 音频{r.get('audio_dur','?')}s" if r.get("audio_dur") else ""
        print(f"   {mark} {r['result']} {r['sec']}s{extra} {r.get('code','')} {r.get('detail','')}", flush=True)
    print("\n" + "=" * 70)
    print("冒烟汇总")
    print("=" * 70)
    for r in results:
        mark = {"PASS": "✅", "FAIL": "❌"}.get(r["result"], "⚠️")
        line = f"{mark} {r['engine']:24s} {r['result']:8s} {r['sec']:7.1f}s"
        if r.get("audio_dur"):
            line += f" 音频{r['audio_dur']}s"
        if r.get("detail"):
            line += f" {r['detail'][:80]}"
        print(line)
    n_pass = sum(1 for r in results if r["result"] == "PASS")
    print(f"\n共 {len(results)}：PASS {n_pass} / FAIL {sum(1 for r in results if r['result']=='FAIL')} / 其他 {len(results)-n_pass-sum(1 for r in results if r['result']=='FAIL')}")


if __name__ == "__main__":
    main()
