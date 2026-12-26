#!/usr/bin/env python3
"""
TTS 天梯榜路由

读取 scripts/tls_leaderboard.py 落盘的评测记录（records/leaderboard/*.json），
聚合出两条赛道（随机生成 / 克隆）的引擎排名，并提供单条记录明细与示例音频地址。
评分脚本见 scripts/tts_leaderboard.py 与 scripts/tcf_local.py。
"""

import os
import json
import statistics
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from backend.config import PROJECT_ROOT
from backend.logger_config import system_logger

router = APIRouter()

# 评测记录目录（评分脚本落盘位置）
LEADERBOARD_DIR = os.path.join(PROJECT_ROOT, "records", "leaderboard")

# 结果字段名映射：记录内 mos 字段 → 对外展示名
METRIC_LABELS = {
    "utmos": "UTMOS",
    "OVRL": "DNSMOS-OVRL",
    "mos_pred": "NISQA",
    "wer": "WER",
    "tcf": "TCF",
}


def _load_records():
    """读取全部评测记录（只读，不缓存——记录量仅数百条）"""
    recs = []
    if not os.path.isdir(LEADERBOARD_DIR):
        return recs
    for fn in sorted(os.listdir(LEADERBOARD_DIR)):
        # 只加载评测记录 json；leaderboard.md 报告等文件跳过
        if not fn.endswith(".json") or fn.startswith("leaderboard"):
            continue
        try:
            with open(os.path.join(LEADERBOARD_DIR, fn), encoding="utf-8") as f:
                recs.append(json.load(f))
        except Exception as e:
            system_logger.warning(f"【天梯榜】读取记录失败 {fn}: {e}")
    return recs


def _agg(records, metric):
    """均值聚合；空列表返回 None"""
    vals = [r.get("mos", {}).get(metric) for r in records]
    vals = [v for v in vals if isinstance(v, (int, float))]
    return round(statistics.mean(vals), 4) if vals else None


def _sample_count(records):
    ok = [r for r in records if r.get("status") == "completed"]
    return len(ok), len(records) - len(ok)


@router.get("/summary")
async def leaderboard_summary():
    """两条赛道的引擎排名汇总。

    返回结构：
    {
      "generated_at": <目录最新记录的落盘时间或当前时间>,
      "tracks": {
        "random": [{engine, name, rank, metrics{...}, elapsed_s, rtf, ok, failed}, ...],
        "clone": [...]
      },
      "texts": [测试文本列表],
      "notes": 未参赛说明等
    }
    """
    recs = _load_records()
    if not recs:
        raise HTTPException(status_code=404, detail="暂无天梯榜数据，请先运行 scripts/tts_leaderboard.py")

    # 引擎中文名（与评测脚本 ENGINES 注册表一致；记录里已带 engine key）
    names = {
        "voxcpm": "VoxCPM", "qwen3tts": "Qwen3-TTS", "omnivoice": "OmniVoice",
        "cosyvoice": "CosyVoice", "pilottts": "PilotTTS", "gptsovits": "GPT-SoVITS",
        "dotstts": "dots.tts", "fishspeech": "Fish-Speech", "indextts": "IndexTTS",
        "fireredtts": "FireRedTTS2", "fireredtts3": "FireRedTTS3", "auk": "AuK",
        "breeze": "Breeze TTS 2", "fcosyvoice": "Faster CosyVoice", "drama3": "Drama 3",
        "mingtts": "Ming-3.0-TTS",
        "gptsovits-v5turbo": "GPT-SoVITS V5 Turbo", "gptsovits-v5dev": "GPT-SoVITS V5 Dev",
    }

    texts = []
    for r in recs:
        if r.get("text") and r["text"] not in texts:
            texts.append(r["text"])

    tracks = {}
    for track in ("random", "clone"):
        rows = []
        engines = sorted({r["engine"] for r in recs if r.get("track") == track})
        for eng in engines:
            sub = [r for r in recs if r["engine"] == eng and r.get("track") == track]
            ok, failed = _sample_count(sub)
            done = [r for r in sub if r.get("status") == "completed"]
            if not done:
                continue
            elapsed = [r["elapsed_s"] for r in done if isinstance(r.get("elapsed_s"), (int, float))]
            rtf = [r["rtf"] for r in done if isinstance(r.get("rtf"), (int, float))]
            metrics = {label: _agg(done, key) for key, label in METRIC_LABELS.items()}
            rows.append({
                "engine": eng,
                "name": names.get(eng, eng),
                "metrics": metrics,
                "elapsed_s": round(statistics.mean(elapsed), 2) if elapsed else None,
                "rtf": round(statistics.mean(rtf), 2) if rtf else None,
                "ok": ok,
                "failed": failed,
            })
        # 排序：克隆赛道按 TCF，随机赛道按 UTMOS；缺值沉底
        key = "TCF" if track == "clone" else "UTMOS"
        rows.sort(key=lambda r: (r["metrics"].get(key) is None, -(r["metrics"].get(key) or 0)))
        for i, r in enumerate(rows, 1):
            r["rank"] = i
        tracks[track] = rows

    newest = 0
    for fn in os.listdir(LEADERBOARD_DIR):
        try:
            newest = max(newest, os.path.getmtime(os.path.join(LEADERBOARD_DIR, fn)))
        except OSError:
            pass

    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(newest)) if newest else None,
        "sample_total": len(recs),
        "texts": texts,
        "tracks": tracks,
        "notes": [
            "UTMOS / DNSMOS-OVRL / NISQA：无参考音质分（AudioMOS 服务，越高越好）",
            "WER：WeNet 转写与测试文本的字符错误率（本地计算，越低越准）",
            "TCF：CAM++ 说话人嵌入与参考音频的余弦相似度（本地计算，越高越像）",
            "未参赛：FireRedTTS2 权重未下载（由 FireRedTTS3 代战）；ChatTTS/OpenVoice/F5-TTS 未实际开放；YuE/Dasheng 为歌曲/音效生成非朗读 TTS，纯 VC 类（SeedVC/MeanVC/Vevo/SoVITS）不在评比范围",
        ],
    }


@router.get("/records")
async def leaderboard_records(
    engine: Optional[str] = None,
    track: Optional[str] = Query(None, description="random / clone"),
    status: Optional[str] = Query(None, description="completed / failed"),
):
    """单条评测记录明细（含示例音频 URL，音频经 /leaderboard-audio/ 静态挂载）"""
    recs = _load_records()
    out = []
    for r in recs:
        if engine and r.get("engine") != engine:
            continue
        if track and r.get("track") != track:
            continue
        if status and r.get("status") != status:
            continue
        item = dict(r)
        wav = r.get("wav")
        # 记录里的 wav 是绝对路径，转成静态挂载 URL（仅允许目录内文件，防穿越）
        if wav and os.path.isfile(wav):
            try:
                rel = os.path.relpath(wav, LEADERBOARD_DIR)
                if not rel.startswith(".."):
                    item["audio_url"] = f"/leaderboard-audio/{rel.replace(os.sep, '/')}"
            except ValueError:
                pass
        out.append(item)
    return {"total": len(out), "records": out}
