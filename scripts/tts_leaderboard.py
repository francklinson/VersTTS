#!/usr/bin/env python3
"""
TTS 性能天梯榜评测脚本
=====================

双赛道评测全部已实际实现开放的 TTS 引擎（剔除 chattts/openvoice/f5tts 等未开放方案，
剔除 seedvc/meanvc/vevo/sovits 等纯 VC 类）：

  赛道 A「随机生成」：各引擎的预设/描述/随机音色合成，评音质（UTMOS/DNSMOS/NISQA/WER）
  赛道 B「克隆」：    用统一参考音频克隆，评音色相似度（TCF）+ 音质

指标来源：AudioMOS 服务（http://10.15.192.30:8002），性能指标（RTF/耗时）本地计时。

用法：
    .venv/bin/python scripts/tts_leaderboard.py --engine voxcpm --track random      # 单引擎单赛道
    .venv/bin/python scripts/tts_leaderboard.py --engine all --track all           # 全量
    .venv/bin/python scripts/tts_leaderboard.py --report                           # 仅从缓存重出报告

产物：
    records/leaderboard/           # 每条音频 + 元数据 JSON（缓存，可断点续跑）
    records/leaderboard/leaderboard.md
"""

import argparse
import json
import mimetypes
import os
import sys
import time
import urllib.parse
import urllib.request
import ssl

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "records", "leaderboard")

# ============ 服务配置 ============
VT_BASE = os.environ.get("VT_BASE", "https://127.0.0.1:8006")
# 登录凭据只读环境变量，不设默认值（评审意见：明文密码不得入库）
VT_USER = os.environ.get("VT_USER")
VT_PASS = os.environ.get("VT_PASS")
if not VT_USER or not VT_PASS:
    print("错误: 请通过环境变量 VT_USER / VT_PASS 提供登录账号与密码，"
          "例如: VT_USER='xxx@tp-link.com.cn' VT_PASS='***' python scripts/tts_leaderboard.py",
          file=sys.stderr)
    sys.exit(1)
MOS_BASE = os.environ.get("MOS_BASE", "http://10.15.192.30:8002")

_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE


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


def _http_multipart(url, fields, files, headers, timeout=120):
    """files: [(name, filename, path)]；fields: dict[str, str]
    字段值与文件名均按 UTF-8 显式编码（含中文），boundary 用强随机串避免与内容冲突"""
    import uuid
    boundary = "LB" + uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode()
            + str(v).encode("utf-8")
            + b"\r\n"
        )
    for name, filename, path in files:
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with open(path, "rb") as f:
            content = f.read()
        parts.append(
            (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; "
                f"filename=\"{filename}\"\r\nContent-Type: {ctype}\r\n\r\n"
            ).encode()
            + content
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


class Auth:
    """两个服务的登录 token（模块级缓存）"""

    _vt = None
    _mos = None

    @classmethod
    def vt(cls):
        if cls._vt is None:
            body = urllib.parse.urlencode(
                {"username": VT_USER, "password": VT_PASS}
            ).encode()
            cls._vt = _http(
                "POST", f"{VT_BASE}/auth/login", data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )["access_token"]
        return cls._vt

    @classmethod
    def mos(cls):
        if cls._mos is None:
            body = urllib.parse.urlencode(
                {"username": VT_USER, "password": VT_PASS}
            ).encode()
            cls._mos = _http(
                "POST", f"{MOS_BASE}/api/auth/login", data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )["access_token"]
        return cls._mos


# ============ 基准集 ============
# 10 条纯中文测试文本：短句/长句/数字/日期/标点语气/口语/新闻体/多分句
BENCH_TEXTS = [
    "今天天气真不错，我们一起去公园散步吧。",
    "人工智能技术正在深刻改变我们的生活方式和工作模式，语音合成作为人机交互的重要入口，其自然度和表现力直接影响用户体验。",
    "他的电话号码是一三八零零一二三四五六，邮箱后缀是数字二零二六。",
    "二〇二六年九月十七日，星期四，农历八月初七。",
    "哇！这里的风景太美了，简直让人惊叹不已！",
    "那个……我觉得吧，这事儿吧，还是得再商量商量，你说是不是？",
    "据国家统计局最新发布的数据显示，今年前三季度全国居民消费价格指数同比上涨百分之零点三，市场运行总体平稳。",
    "清晨，阳光透过窗帘洒进房间；午后，微风拂过湖面泛起涟漪；傍晚，晚霞染红了半边天空。",
    "吃葡萄不吐葡萄皮，不吃葡萄倒吐葡萄皮。",
    "会议将于明天上午九点半在三号会议室准时召开，请各部门负责人提前十分钟到场签到，并携带上季度的业绩报表。",
]

# 克隆赛道统一音色（说话人库里已有，均带参考文本）
CLONE_SPEAKERS = {
    "male": "spk_1778225851495",   # 男声1
    "female": "spk_1778305781996", # 女声1
}

# 随机生成赛道统一音色描述（描述类引擎共用，保证可比）
VOICE_DESC = "用标准普通话女声朗读，音色温柔亲切，语速适中，语气自然平和"
# OmniVoice voice_design 只接受标签词表（逗号分隔）：性别/年龄/音调/方言
VOICE_DESC_TAGS = "女,青年,中音调"

# ============ 引擎注册表 ============
# track 字段含义：
#   random_submit / clone_submit: 组装 /tasks/submit FormData 的额外字段
#   random_extra: 该引擎随机赛道特有参数
ENGINES = {
    "voxcpm": {
        "name": "VoxCPM",
        "tracks": {
            "random": {"mode": "base"},
            "clone": {"mode": "clone", "need_speaker": True},
        },
    },
    "qwen3tts": {
        "name": "Qwen3-TTS",
        "tracks": {
            # base 模式内部会拉阿里云默认参考音频，本环境弱证书 SSL 失败，
            # 改用 custom_voice 预设音色作为随机赛道
            "random": {"mode": "custom_voice", "extra": {"speaker": "vivian"}},
            "clone": {"mode": "voice_clone", "need_speaker": True},
        },
    },
    "omnivoice": {
        "name": "OmniVoice",
        "tracks": {
            # voice_design 只接受标签词表（性别/年龄/音调/方言），非自然语言
            "random": {"mode": "voice_design", "extra": {"voice_design_prompt": VOICE_DESC_TAGS}},
            "clone": {"mode": "voice_clone", "need_speaker": True},
        },
    },
    "cosyvoice": {
        "name": "CosyVoice",
        "tracks": {
            # instruct 模式必须有参考音频（服务端校验），无纯随机赛道；
            # 克隆赛道带 speaker + 统一指令文本
            "clone": {"mode": "instruct", "extra": {"instruct_text": VOICE_DESC}, "need_speaker": True},
        },
    },
    "pilottts": {
        "name": "PilotTTS",
        "tracks": {
            # emotion 模式也需要参考音频，无纯随机赛道
            "clone": {"mode": "voice_clone", "need_speaker": True},
        },
    },
    "gptsovits": {
        "name": "GPT-SoVITS",
        "tracks": {
            # GPT-SoVITS 只支持克隆，无随机赛道
            "clone": {"mode": "clone", "need_speaker": True},
        },
    },
    "dotstts": {
        "name": "dots.tts",
        "tracks": {
            "random": {"mode": "instruct", "extra": {"instruct_text": VOICE_DESC}},
            "clone": {"mode": "voice_clone", "need_speaker": True},
        },
    },
    "fishspeech": {
        "name": "Fish-Speech",
        "tracks": {
            "random": {"mode": "voice_design", "extra": {"voice_design_prompt": VOICE_DESC}},
            "clone": {"mode": "voice_clone", "need_speaker": True},
        },
    },
    "indextts": {
        "name": "IndexTTS",
        "tracks": {
            # free 模式必须有参考音频（无纯随机），带 speaker 即克隆
            "clone": {"mode": "free", "need_speaker": True},
        },
    },
    "fireredtts": {
        "name": "FireRedTTS2（权重缺失，预期失败）",
        "tracks": {
            "random": {"mode": "random"},
            "clone": {"mode": "clone", "need_speaker": True},
        },
    },
    "fireredtts3": {
        "name": "FireRedTTS3",
        "tracks": {
            "random": {"mode": "voice_design", "extra": {"voice_design_prompt": VOICE_DESC}},
            "clone": {"mode": "clone", "need_speaker": True},
        },
    },
    "auk": {
        "name": "AuK",
        "tracks": {
            # instruct_tts 是音色描述合成（随机赛道）；zeroshot_tts 是克隆。
            # AuK handler 不读 task.text，text 必须放进 instruction_params
            "random": {
                "mode": "instruct_tts",
                "instruction_params_base": {"voice_description": VOICE_DESC},
                "text_in_params": True,
            },
            "clone": {
                "mode": "zeroshot_tts",
                "need_speaker": True,
                "text_in_params": True,
            },
        },
    },
    "breeze": {
        "name": "Breeze TTS 2",
        "tracks": {
            # voice_design：自然语言描述造音色（handler 自动 cfg=4）
            "random": {"mode": "voice_design", "extra": {"voice_design_prompt": VOICE_DESC}},
            "clone": {"mode": "voice_clone", "need_speaker": True},
        },
    },
    "fcosyvoice": {
        "name": "Faster CosyVoice",
        "tracks": {
            # vLLM 加速 CosyVoice3，仅零样本克隆（参考音频+精确文字稿），无随机赛道
            "clone": {"mode": "voice_clone", "need_speaker": True},
        },
    },
    "drama3": {
        "name": "Drama 3",
        "tracks": {
            "random": {"mode": "tts_plain"},
            "clone": {"mode": "voice_clone", "need_speaker": True},
        },
    },
    "mingtts": {
        "name": "Ming-3.0-TTS",
        "tracks": {
            "random": {"mode": "voice_design", "extra": {"voice_design_prompt": VOICE_DESC}},
            "clone": {"mode": "tts", "need_speaker": True},
        },
    },
    "gptsovits-v5turbo": {
        "name": "GPT-SoVITS V5 Turbo",
        "model": "gptsovits",
        "tracks": {
            "clone": {"mode": "clone", "need_speaker": True,
                      "extra": {"version": "v5turbo"}},
        },
    },
    "gptsovits-v5dev": {
        "name": "GPT-SoVITS V5 Dev",
        "model": "gptsovits",
        "tracks": {
            "clone": {"mode": "clone", "need_speaker": True,
                      "extra": {"version": "v5dev"}},
        },
    },
}


# ============ VersTTS 侧：提交与轮询 ============
def vt_submit(engine, track_cfg, text, speaker_id=None):
    """提交一条任务，返回 task_id。
    engine 是注册表 key；实际提交的 model 名默认同 key，
    但变体引擎（如 gptsovits-v5turbo）通过 "model" 字段指定真实 model。"""
    model = ENGINES[engine].get("model", engine)
    fields = {"model": model, "mode": track_cfg["mode"], "text": text}
    if track_cfg.get("need_speaker") and speaker_id:
        fields["speaker_id"] = speaker_id
    if track_cfg.get("text_in_params"):
        # AuK 等引擎的 handler 不读 task.text，需把 text 注入 instruction_params
        ip = dict(track_cfg.get("instruction_params_base") or {})
        ip["text"] = text
        fields["instruction_params"] = json.dumps(ip, ensure_ascii=False)
    fields.update(track_cfg.get("extra", {}))
    r = _http_multipart(
        f"{VT_BASE}/tasks/submit",
        fields, [], {"Authorization": f"Bearer {Auth.vt()}"},
    )
    if not r.get("success"):
        raise RuntimeError(f"提交失败: {r}")
    return r["task_id"]


def vt_wait(task_id, timeout=600):
    """轮询到终态，返回 (status, audio_url, elapsed_seconds)"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = _http(
            "GET",
            f"{VT_BASE}/tasks/{task_id}/status",
            headers={"Authorization": f"Bearer {Auth.vt()}"},
        )
        st = r.get("status")
        if st in ("completed", "failed", "cancelled"):
            return st, r.get("audio_url"), time.time() - t0, r.get("error_message")
        time.sleep(3)
    return "timeout", None, time.time() - t0, None


def vt_download(audio_url, dest):
    """下载 /audio/xxx.wav 到本地"""
    url = f"{VT_BASE}{urllib.parse.quote(audio_url)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {Auth.vt()}"})
    with urllib.request.urlopen(req, timeout=120, context=_ssl_ctx) as resp, open(dest, "wb") as f:
        f.write(resp.read())


def audio_duration(path):
    """用 soundfile 取音频时长（秒）"""
    import soundfile as sf
    info = sf.info(path)
    return info.frames / info.samplerate


# ============ AudioMOS 侧：上传评分 ============
# 随机赛道指标：纯音质 + 智能性；克隆赛道追加 TCF 相似度需带参考音频
MOS_METRICS_RANDOM = ["utmos", "dnsmos", "nisqa"]
MOS_METRICS_CLONE = ["utmos", "dnsmos", "nisqa"]
# WER/TCF 已改由 scripts/tcf_local.py 本地计算（AudioMOS API 的有参考分支
# 要求测试音频包含参考音频内容，TTS 克隆音频内容不同，永远拿 0 分）


def mos_score(files_with_gt, track_is_clone=False):
    """
    files_with_gt: [(local_path, gt_text)]（同文件名上传）
    上传 → 触发处理 → 轮询 → 返回 {filename: {metric: value}}
    """
    headers = {"Authorization": f"Bearer {Auth.mos()}"}
    files = [("files", os.path.basename(p), p) for p, _ in files_with_gt]
    # AudioMOS 的带参考指标靠"同名参考音频"或参考库；WER 靠参考库 GT 文本。
    # 简化：仅上传合成音频，WER/TCF 依赖服务端参考库指纹匹配（未命中则该项为空）。
    metrics = MOS_METRICS_CLONE if track_is_clone else MOS_METRICS_RANDOM
    r = _http_multipart(f"{MOS_BASE}/api/mos/upload", {"metrics": json.dumps(metrics)}, files, headers)
    task_id = r["task_id"]
    _http("POST", f"{MOS_BASE}/api/mos/process/{task_id}", headers=headers)
    # 轮询
    t0 = time.time()
    while time.time() - t0 < 1800:
        r = _http("GET", f"{MOS_BASE}/api/mos/tasks/{task_id}", headers=headers)
        if r.get("status") == "completed":
            break
        if r.get("status") == "failed":
            raise RuntimeError(f"MOS 任务失败: {r.get('message')}")
        time.sleep(10)
    else:
        raise TimeoutError("MOS 任务超时")
    res = _http("GET", f"{MOS_BASE}/api/mos/results/{task_id}", headers=headers)
    # results.results: [{文件名: ..., 各指标}]
    out = {}
    for row in res.get("results", []):
        fname = row.get("文件名") or row.get("filename")
        out[fname] = {k: v for k, v in row.items() if k not in ("文件名", "filename")}
    return out


# ============ 主流程 ============
def bench_key(engine, track, ti, spk=None):
    spk = spk or "rand"
    return f"{engine}_{track}_t{ti:02d}_{spk}"


def _text_index(text):
    """文本 → 基准集序号（找不到时用 hash 兜底）"""
    try:
        return BENCH_TEXTS.index(text)
    except ValueError:
        return abs(hash(text)) % 1000


def run_one(engine, track, ti, text, speaker_id=None):
    """跑一条基准并落盘缓存；已缓存则直接返回"""
    key = bench_key(engine, track, ti, speaker_id)
    meta_path = os.path.join(OUT_DIR, f"{key}.json")
    wav_path = os.path.join(OUT_DIR, f"{key}.wav")
    if os.path.exists(meta_path) and os.path.exists(wav_path):
        with open(meta_path) as f:
            return json.load(f)

    track_cfg = ENGINES[engine]["tracks"][track]
    t_submit = time.time()
    task_id = vt_submit(engine, track_cfg, text, speaker_id)
    status, audio_url, elapsed, err = vt_wait(task_id)
    rec = {
        "engine": engine, "track": track, "text": text,
        "speaker_id": speaker_id, "task_id": task_id,
        "status": status, "elapsed_s": round(elapsed, 2),
    }
    if status == "completed" and audio_url:
        vt_download(audio_url, wav_path)
        rec["wav"] = wav_path
        rec["duration_s"] = round(audio_duration(wav_path), 2)
        rec["rtf"] = round(rec["elapsed_s"] / rec["duration_s"], 3) if rec["duration_s"] else None
    else:
        rec["error"] = err or status
    with open(meta_path, "w") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    return rec


def score_track(engine, track, recs):
    """把该引擎该赛道所有已完成音频打包送 AudioMOS（整批一次上传更高效）"""
    # 需要补 API 无参考指标（utmos/OVRL）的记录：没有 mos 或缺 utmos 都算
    done = [r for r in recs
            if r.get("wav") and not (r.get("mos", {}).get("utmos") or r.get("mos", {}).get("OVRL"))]
    if not done:
        return
    batch = [(r["wav"], r["text"]) for r in done]
    try:
        results = mos_score(batch, track_is_clone=(track == "clone"))
    except Exception as e:
        print(f"  [MOS] {engine}/{track} 评分失败: {e}")
        return
    for r in done:
        fname = os.path.basename(r["wav"])
        api_mos = results.get(fname, {})
        # 合并而非覆盖：保留 tcf_local.py 本地算出的 tcf/wer/asr_text
        r.setdefault("mos", {}).update(api_mos)
        meta_path = os.path.join(OUT_DIR, f"{bench_key(r['engine'], r['track'], _text_index(r['text']), r['speaker_id'])}.json")
        with open(meta_path, "w") as f:
            json.dump(r, f, ensure_ascii=False, indent=1)


def load_all():
    """读取全部缓存记录"""
    recs = []
    if not os.path.isdir(OUT_DIR):
        return recs
    for fn in os.listdir(OUT_DIR):
        if fn.endswith(".json") and not fn.startswith("leaderboard"):
            with open(os.path.join(OUT_DIR, fn)) as f:
                recs.append(json.load(f))
    return recs


def fmt(v, nd=2):
    return f"{v:.{nd}f}" if isinstance(v, (int, float)) else "—"


def make_report(recs):
    """聚合生成 markdown 天梯榜"""
    lines = [
        "# TTS 性能天梯榜",
        "",
        f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')} ｜ 文本数：{len(BENCH_TEXTS)} 条纯中文 ｜ "
        f"随机赛道指标：UTMOS / DNSMOS-OVRL / NISQA / WER ｜ 克隆赛道追加：TCF 音色相似度 ｜ "
        "性能：耗时 / RTF（耗时÷音频时长）",
        "",
        "指标说明：UTMOS / DNSMOS-OVRL / NISQA 为无参考音质分（AudioMOS 服务）；"
        "WER 为 WeNet 转写与测试文本的字符错误率（本地计算，越低越准）；"
        "TCF 为 CAM++ 说话人嵌入与参考音频的余弦相似度（本地计算，越高越像）。",
        "",
        "未参赛：FireRedTTS2 引擎代码已接入但预训练权重从未下载"
        "（`algorithms/FireRedTTS2/pretrained_models/` 不存在，HF FireRedTeam/FireRedTTS2 约 20.8GB），"
        "由后继版本 FireRedTTS3 参赛；ChatTTS/OpenVoice/F5-TTS 未实际开放，已剔除；"
        "YuE/Dasheng 为歌曲/音效生成非朗读 TTS，纯 VC 类（SeedVC/MeanVC/Vevo/SoVITS）不在评比范围。",
        "",
    ]
    import statistics
    for track, title in [("random", "赛道 A：随机生成（音质）"),
                         ("clone", "赛道 B：克隆（相似度 + 音质）")]:
        lines += [f"## {title}", ""]
        rows = []
        for eng, cfg in ENGINES.items():
            if track not in cfg["tracks"]:
                continue
            sub = [r for r in recs if r["engine"] == eng and r["track"] == track and r.get("status") == "completed"]
            if not sub:
                continue
            def agg(metric, nd=2):
                vals = [r.get("mos", {}).get(metric) for r in sub]
                vals = [v for v in vals if isinstance(v, (int, float))]
                # NISQA 结果列名是 mos_pred（NISQA-MOS 预测值）
                if not vals and metric == "nisqa":
                    vals = [r.get("mos", {}).get("mos_pred") for r in sub]
                    vals = [v for v in vals if isinstance(v, (int, float))]
                return round(statistics.mean(vals), nd) if vals else None
            elapsed = [r["elapsed_s"] for r in sub]
            rtf = [r.get("rtf") for r in sub if r.get("rtf")]
            ok = len(sub)
            total = len(sub) + len([r for r in recs if r["engine"] == eng and r["track"] == track and r.get("status") != "completed"])
            row = {
                "engine": cfg["name"],
                "utmos": agg("utmos"), "ovrl": agg("OVRL"), "nisqa": agg("nisqa"),
                "wer": agg("wer", 4), "tcf": agg("tcf"),
                "elapsed": round(statistics.mean(elapsed), 1) if elapsed else None,
                "rtf": round(statistics.mean(rtf), 2) if rtf else None,
                "ok": f"{ok}/{total}",
            }
            rows.append(row)
        # 排序：克隆赛道按 TCF 优先，随机赛道按 UTMOS 优先
        if track == "clone":
            rows.sort(key=lambda r: (r["tcf"] is None, -(r["tcf"] or 0)))
        else:
            rows.sort(key=lambda r: (r["utmos"] is None, -(r["utmos"] or 0)))
        if track == "clone":
            lines += ["| 排名 | 引擎 | TCF相似度 | UTMOS | DNSMOS-OVRL | NISQA | WER | 平均耗时(s) | RTF | 成功 |",
                      "|---|---|---|---|---|---|---|---|---|---|"]
            for i, r in enumerate(rows, 1):
                lines.append(f"| {i} | {r['engine']} | {fmt(r['tcf'])} | {fmt(r['utmos'])} | {fmt(r['ovrl'])} | "
                             f"{fmt(r['nisqa'])} | {fmt(r['wer'],4)} | {fmt(r['elapsed'],1)} | {fmt(r['rtf'])} | {r['ok']} |")
        else:
            lines += ["| 排名 | 引擎 | UTMOS | DNSMOS-OVRL | NISQA | WER | 平均耗时(s) | RTF | 成功 |",
                      "|---|---|---|---|---|---|---|---|---|"]
            for i, r in enumerate(rows, 1):
                lines.append(f"| {i} | {r['engine']} | {fmt(r['utmos'])} | {fmt(r['ovrl'])} | {fmt(r['nisqa'])} | "
                             f"{fmt(r['wer'],4)} | {fmt(r['elapsed'],1)} | {fmt(r['rtf'])} | {r['ok']} |")
        lines.append("")

    # 失败明细
    fails = [r for r in recs if r.get("status") != "completed"]
    if fails:
        lines += ["## 失败明细", "", "| 引擎 | 赛道 | 错误 |", "|---|---|---|"]
        for r in fails:
            lines.append(f"| {r['engine']} | {r['track']} | {str(r.get('error'))[:80]} |")
        lines.append("")

    path = os.path.join(OUT_DIR, "leaderboard.md")
    with open(path, "w") as f:
        f.write("\n".join(lines))
    print(f"\n报告已生成: {path}")
    print("\n".join(lines))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", default="all", help="引擎 key 或 all")
    ap.add_argument("--track", default="all", choices=["all", "random", "clone"])
    ap.add_argument("--texts", type=int, default=0, help="只用前 N 条文本（0=全部10条）")
    ap.add_argument("--report", action="store_true", help="仅从缓存生成报告，不跑生成")
    args = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)

    if args.report:
        make_report(load_all())
        return

    engines = list(ENGINES) if args.engine == "all" else args.engine.split(",")
    tracks = ["random", "clone"] if args.track == "all" else [args.track]
    texts = BENCH_TEXTS[: args.texts] if args.texts else BENCH_TEXTS

    all_recs = load_all()
    for eng in engines:
        if eng not in ENGINES:
            print(f"未知引擎: {eng}，可选: {', '.join(ENGINES)}")
            continue
        # 引擎切换前卸载主进程常驻引擎显存，避免跨引擎同卡 OOM
        # （AuK flash ~13GB / Fish-Speech 峰值 21GB 与本地引擎槽位易撞卡）
        try:
            _http("POST", f"{VT_BASE}/services/main/unload_all", headers={"Authorization": f"Bearer {Auth.vt()}"})
        except Exception:
            pass
        for track in tracks:
            if track not in ENGINES[eng]["tracks"]:
                continue
            recs = []
            n_done = 0
            for ti, text in enumerate(texts):
                speakers = CLONE_SPEAKERS.values() if track == "clone" else [None]
                for spk in speakers:
                    key = bench_key(eng, track, ti, spk)
                    cached = next((r for r in all_recs if r.get("_key") == key), None)
                    if cached and cached.get("status") == "completed":
                        recs.append(cached)
                        n_done += 1
                        continue
                    print(f"[{eng}/{track}] 文本{ti+1}/{len(texts)}{'/'+spk if spk else ''} ...", flush=True)
                    rec = run_one(eng, track, ti, text, spk)
                    rec["_key"] = key
                    recs.append(rec)
                    print(f"    → {rec['status']} ({rec['elapsed_s']}s)"
                          + (f" RTF={rec.get('rtf')}" if rec.get("rtf") else "")
                          + (f" ERR={rec.get('error','')[:60]}" if rec.get("error") else ""), flush=True)
            # 批量送 MOS 评分
            print(f"[{eng}/{track}] 批量 MOS 评分（{n_done}/{len(texts)*len(CLONE_SPEAKERS) if track=='clone' else len(texts)} 条）...", flush=True)
            score_track(eng, track, recs)

    # 本地补算 WER（两条赛道）与 TCF（克隆赛道）：见 scripts/tcf_local.py
    run_local_scoring()

    make_report(load_all())


def run_local_scoring():
    """用 AudioMOS 同款模型本地补算 WER/TCF（需 AudioMOS 的 venv）"""
    import subprocess
    venv_py = "/mnt/test/scripts/label-studio-zch/label-studio-ml-backend/label_studio_ml/examples/voice_mos/.venv/bin/python"
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tcf_local.py")
    cmd = [venv_py, script, "--records", OUT_DIR]
    print("[local] 本地补算 WER/TCF ...", flush=True)
    subprocess.run(cmd, check=False)


if __name__ == "__main__":
    main()
