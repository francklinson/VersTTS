#!/usr/bin/env python3
"""Breeze TTS 2 按天梯榜协议跑克隆赛道：10 文本 × 2 音色（男声1/女声1）。

不走 /tasks/submit（Breeze 尚未集成为微服务），直接调本地 infer.py 的
runtime；但产物与 records/leaderboard/*.json 同格式，方便 tcf_local.py
和 make_report 直接消费。

用法:
    CUDA_VISIBLE_DEVICES=7 .venv/bin/python scripts/breeze_leaderboard_run.py [--seed 42]
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

VT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VT_ROOT / "lib/breeze_deps"))
sys.path.insert(0, str(VT_ROOT / "models/Breeze-TTS/breeze-tts"))

OUT_DIR = VT_ROOT / "records/leaderboard"
BREEZE_CKPT = VT_ROOT / "models/Breeze-TTS/Breeze-TTS-2"

# 与 scripts/tts_leaderboard.py 完全一致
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

# 天梯榜 CLONE_SPEAKERS；男声1 虽已从 speakers_db 删除，wav/文字稿仍在
SPEAKERS = {
    "male": ("spk_1778225851495",
             VT_ROOT / "speakers/speaker_1778225851_男声1.wav",
             "他为儿子买了一整根甘蔗，市区的停车收费将大幅提高，他醒来后发现自己脸上有黑眼圈。"),
    "female": ("spk_1778305781996",
               VT_ROOT / "speakers/speaker_1778305781_女声1.wav",
               "你好，请问附近有什么好吃的餐厅吗？我想尝尝当地的特色美食。"),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--device", default="cuda:0")
    args = ap.parse_args()

    import numpy as np
    import soundfile as sf
    from breeze_infer.runtime import (
        load_runtime,
        set_all_seeds,
        update_generation_config_for_breeze,
    )
    from breeze_infer.templates import get_template, prepare_inputs, select_template_name
    from models.fast_streaming import FastBreezeStreamingRuntime, FastStreamingConfig

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    tokenizer, model, audio_tokenizer = load_runtime(
        BREEZE_CKPT, device=args.device, attn_implementation="eager"
    )
    update_generation_config_for_breeze(model)
    print(f"model load: {time.time()-t0:.1f}s")

    cfg = FastStreamingConfig(
        max_new_tokens=1500, max_seq_len=2048, repetition_penalty=1.1
    )
    runtime = FastBreezeStreamingRuntime(model, audio_tokenizer, cfg, tokenizer=tokenizer)
    template = get_template("ref_clone_tata")

    for ti, text in enumerate(BENCH_TEXTS):
        for gender, (spk_id, ref_wav, ref_text) in SPEAKERS.items():
            key = f"breeze_clone_t{ti:02d}_{spk_id}"
            wav_path = OUT_DIR / f"{key}.wav"
            meta_path = OUT_DIR / f"{key}.json"
            if meta_path.exists() and wav_path.exists():
                print(f"[skip] {key}")
                continue

            request = {
                "id": key,
                "text": text,
                "speaker": "S0",
                "ref_audio_path": str(ref_wav),
                "ref_text": ref_text,
            }
            set_all_seeds(args.seed)
            inputs = prepare_inputs(
                tokenizer, audio_tokenizer, model, [request], template,
                guidance_scale=1.0, guidance_scale_ref=None, guidance_scale_ins=None,
            )

            t_gen = time.time()
            chunks = []
            for chunk in runtime.iter_audio_chunks(inputs, request_id=key, seed=args.seed):
                chunks.append(chunk.audio)
            elapsed = time.time() - t_gen
            audio = np.concatenate(chunks)
            sf.write(str(wav_path), audio, runtime.sample_rate)

            dur = len(audio) / runtime.sample_rate
            rec = {
                "engine": "breeze", "track": "clone", "text": text,
                "speaker_id": spk_id, "task_id": key, "status": "completed",
                "elapsed_s": round(elapsed, 2),
                "wav": str(wav_path),
                "duration_s": round(dur, 2),
                "rtf": round(elapsed / dur, 3) if dur else None,
                "_key": key,
                "seed": args.seed,
            }
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=1)
            print(f"[done] {key}: dur={dur:.2f}s elapsed={elapsed:.1f}s rtf={rec['rtf']}")


if __name__ == "__main__":
    main()
