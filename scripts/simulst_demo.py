#!/usr/bin/env python3
"""
最简同传系统 v0 —— 普通话语音 → 粤语/英语语音
组件全部现成，本脚本只做编排：
  ASR:  8391 qwen3_asr_06b（Qwen3-ASR-0.6B q8 GGUF，22方言+52语种识别）
  LLM:  企业 litellm 网关 Local-Qwen3-4B（翻译/文白转换）
  TTS:  8390 voxcpm2（VoxCPM2 q8 GGUF，粤/英/普通话单引擎）

用法:
  python scripts/simulst_demo.py --audio in.wav --target yue   # 普通话→粤语
  python scripts/simulst_demo.py --audio in.wav --target en   # 普通话→英语
批处理形态（按句级）；实时 mic 形态后续在编排服务中加 WS。
"""
import argparse
import os
import sys
import time

import requests

AUDIOCPP_ASR = os.environ.get("AUDIOCPP_ASR", "http://127.0.0.1:8391")
AUDIOCPP_TTS = os.environ.get("AUDIOCPP_TTS", "http://127.0.0.1:8390")
LLM_BASE = os.environ.get("LLM_BASE_URL", "https://llmapp.tp-link.com.cn:4000")
LLM_MODEL = os.environ.get("LLM_MODEL", "Local-Qwen3.6-35B-A3B-Project-NoThink")
LLM_KEY = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")

# 粤语用 few-shot（实测 2026-12-16：4B 裸 prompt 会混英文/漏译，few-shot 后仍不稳，
# 网关换 Local-Qwen3.6-35B-A3B-Project-NoThink 后 5 句对拍全对——几时/嘢/唔知/乜/佢/冇嚟）
YUE_SYSTEM = (
    "你是资深粤语翻译。把普通话翻译成地道粤语书面语，使用粤语正字"
    "（嘅、唔、係、佢、哋、畀、喺、嚟、咗、啲、乜、嗰、睇、讲、返、几时）。"
    "严禁混入任何英文单词。只输出译文。"
)
YUE_FEWSHOT = [
    {"role": "user", "content": "翻译：今天天气真好，我们一起去公园散步吧。"},
    {"role": "assistant", "content": "今日天气真好，我哋一齐去公园散步啦。"},
]

PROMPTS = {
    "yue": YUE_SYSTEM,  # 组装时拼 few-shot
    "en": (
        "You are a professional Chinese-English interpreter. "
        "Translate the following spoken Chinese into natural spoken English. "
        "Output only the translation.\nChinese: "
    ),
}


def _llm_messages(text: str, target: str):
    if target == "yue":
        msgs = [{"role": "system", "content": YUE_SYSTEM}] + YUE_FEWSHOT
        msgs.append({"role": "user", "content": f"翻译：{text}"})
        return msgs
    return [{"role": "user", "content": PROMPTS["en"] + text}]


def asr(wav_path: str, language: str = "zh") -> str:
    """8391 Qwen3-ASR-0.6B。音频非 16k 时服务端自行处理。"""
    with open(wav_path, "rb") as f:
        r = requests.post(
            f"{AUDIOCPP_ASR}/v1/audio/transcriptions",
            params={"language": language},
            files={"file": ("audio.wav", f, "audio/wav"),
                   "model": (None, "qwen3_asr_06b")},
            timeout=600,
        )
    r.raise_for_status()
    body = r.json()
    return body.get("text") or ""


def translate(text: str, target: str) -> str:
    """企业 litellm 网关 Local-Qwen3-4B。"""
    r = requests.post(
        f"{LLM_BASE}/v1/chat/completions",
        headers={"Authorization": f"Bearer {LLM_KEY}"},
        json={
            "model": LLM_MODEL,
            "messages": _llm_messages(text, target),
            "temperature": 0.2,
            "max_tokens": 512,
        },
        timeout=120,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


def tts(text: str, out_path: str, language: str) -> float:
    """8390 voxcpm2。language: yue→粤语 zh→普通话 en→英语。"""
    r = requests.post(
        f"{AUDIOCPP_TTS}/v1/audio/speech",
        json={"model": "voxcpm2", "input": text,
              "response_format": "wav", "language": language},
        timeout=600,
    )
    r.raise_for_status()
    with open(out_path, "wb") as f:
        f.write(r.content)
    return len(r.content) / 32000.0  # 16kHz mono 16bit ≈ 32000 B/s 粗算时长


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--target", choices=["yue", "en"], default="yue")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    out = args.out or f"/tmp/simulst_out_{args.target}.wav"
    t = {}

    t0 = time.time()
    zh = asr(args.audio)
    t["asr"] = time.time() - t0
    print(f"[ASR ] {t['asr']:5.1f}s | {zh}")

    t0 = time.time()
    tgt_text = translate(zh, args.target)
    t["llm"] = time.time() - t0
    print(f"[LLM ] {t['llm']:5.1f}s | {tgt_text}")

    lang = {"yue": "yue", "en": "en"}[args.target]
    t0 = time.time()
    dur = tts(tgt_text, out, lang)
    t["tts"] = time.time() - t0
    print(f"[TTS ] {t['tts']:5.1f}s | {out} (~{dur:.1f}s 音频)")

    print(f"[SUM] 总耗时 {sum(t.values()):.1f}s | 各段 {t}")


if __name__ == "__main__":
    main()
