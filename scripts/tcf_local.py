#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地 TCF（音色还原度）+ WER（可懂度）评分：与 AudioMOS 同构。

AudioMOS 的 TCF = CAM++ (damo/speech_campplus_sv_zh-cn_16k-common) 说话人嵌入
余弦相似度；WER = WeNet wenetspeech 转写 vs ground truth 的字符级编辑距离。
但其 API 入口为「内容匹配」设计（预检测阶段要求测试音频含参考音频的内容才走
有参考分支），克隆 TTS 音频说的是另一段文本，永远进不了有参考分支，TCF 只能
拿到 0；WER 的 ground truth 也只能是参考库文本，无法用我们的测试文本。

本脚本绕过 API，直接用同一套模型计算：
    TCF(test, ref) = cos(emb(test), emb(ref))          # 克隆赛道
    WER(test, gt_text) = 编辑距离/len(gt_text)          # 两条赛道均可

用法（用 AudioMOS 的 venv，模型已离线）：
    /mnt/test/scripts/label-studio-zch/.../voice_mos/.venv/bin/python \
        scripts/tcf_local.py --records records/leaderboard [--tcf] [--wer]

TCF 参考音频取 speakers_db.json 中克隆用的两个音色（男声1/女声1）。
结果写回每条 record 的 mos["tcf"] / mos["wer"] 字段。
"""
import argparse
import glob
import json
import os
import re
import sys

TCF_MODEL = "/mnt/test/scripts/label-studio-zch/label-studio-ml-backend/label_studio_ml/examples/voice_mos/models/tcf/campplus"
WENET_ROOT = "/mnt/test/scripts/label-studio-zch/label-studio-ml-backend/label_studio_ml/examples/voice_mos/app/algorithms/wenet"
WENET_MODEL = "/mnt/test/scripts/label-studio-zch/label-studio-ml-backend/label_studio_ml/examples/voice_mos/models/wenet"
VT_ROOT = "/mnt/test/scripts/VersTTS/VersTTS"


def load_speaker_refs():
    """返回 {speaker_id: (name, wav_path)}；audio_path 可能是相对路径，统一锚到 VT_ROOT"""
    db = json.load(open(os.path.join(VT_ROOT, "speakers/speakers_db.json")))
    refs = {}
    for s in db["speakers"]:
        p = s["audio_path"]
        if not os.path.isabs(p):
            p = os.path.join(VT_ROOT, p)
        refs[s["id"]] = (s["name"], p)
    return refs


def char_wer(ref: str, hyp: str):
    """字符级编辑距离（与 AudioMOS wer.py 对字符串直接算 edit distance 一致）。"""
    import numpy as np
    r = list(ref)
    h = list(hyp)
    d = np.zeros((len(r) + 1, len(h) + 1), dtype=np.int32)
    for i in range(len(r) + 1):
        d[i][0] = i
    for j in range(len(h) + 1):
        d[0][j] = j
    for i in range(1, len(r) + 1):
        for j in range(1, len(h) + 1):
            if r[i - 1] == h[j - 1]:
                d[i][j] = d[i - 1][j - 1]
            else:
                d[i][j] = min(d[i - 1][j - 1] + 1, d[i][j - 1] + 1, d[i - 1][j] + 1)
    wer = float(d[len(r)][len(h)]) / max(1, len(r))
    wcorr = max(0.0, 1.0 - wer)
    return wer, wcorr


def normalize_text(t: str) -> str:
    """去掉标点/空白/拉丁字母，WER 只比较实际发音内容。"""
    return re.sub(r"[，。、；：？！,.;:?!…—\-\s a-zA-Z]", "", t)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--records", default=os.path.join(VT_ROOT, "records/leaderboard"))
    ap.add_argument("--engine", default=None, help="只处理指定引擎")
    ap.add_argument("--track", default=None, choices=["clone", "random"])
    ap.add_argument("--force", action="store_true", help="已有值也重算")
    ap.add_argument("--tcf", action="store_true", help="计算克隆赛道的 TCF")
    ap.add_argument("--wer", action="store_true", help="计算两条赛道的 WER")
    args = ap.parse_args()
    if not (args.tcf or args.wer):
        args.tcf = args.wer = True

    # 收集待评分记录
    todo = []
    for jf in sorted(glob.glob(os.path.join(args.records, "*.json"))):
        rec = json.load(open(jf))
        if rec.get("status") != "completed" or not rec.get("wav"):
            continue
        if args.engine and rec.get("engine") != args.engine:
            continue
        if args.track and rec.get("track") != args.track:
            continue
        mos = rec.get("mos") or {}
        need = []
        if args.tcf and rec.get("track") == "clone":
            if args.force or "tcf" not in mos:
                need.append("tcf")
        if args.wer:
            if args.force or "wer" not in mos:
                need.append("wer")
        if need:
            todo.append((jf, rec, need))

    if not todo:
        print("没有需要评分的记录")
        return

    speaker_refs = load_speaker_refs()
    needed_speakers = {rec["speaker_id"] for _, rec, need in todo
                       if "tcf" in need and rec.get("speaker_id")}
    for spk in needed_speakers:
        if spk not in speaker_refs:
            print(f"警告：speaker {spk} 不在 speakers_db，相关记录将跳过")

    print(f"待评分记录: {len(todo)}，参考音色: {[speaker_refs.get(s, (s,))[0] for s in sorted(needed_speakers)]}")

    pipe = None
    if any("tcf" in need for _, _, need in todo):
        # 加载 CAM++（与 AudioMOS ToneColorFidelityScore 相同配置）
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            from modelscope.pipelines import pipeline as ms_pipeline
            pipe = ms_pipeline(task="speaker-verification", model=TCF_MODEL, device="cuda")

    wenet_model = None
    if any("wer" in need for _, _, need in todo):
        # 加载 WeNet wenetspeech（与 AudioMOS WerScore 相同模型）
        sys.path.insert(0, WENET_ROOT)
        sys.path.insert(0, os.path.join(WENET_ROOT, "wenet_local"))
        import wenet
        wenet_model = wenet.load_model(WENET_MODEL, device="cuda")
        print("WeNet 模型加载完成")

    import numpy as np
    import soundfile as sf
    from scipy.signal import resample_poly

    def load_16k(path):
        """读音频并重采样到 16k 单声道（modelscope SV pipeline 对非 16k
        输入走 torchaudio sox 重采样，本机缺 libsox.so 会崩，故手动重采样）。"""
        data, fs = sf.read(path, dtype="float32")
        if data.ndim == 2:
            data = data[:, 0]
        if fs != 16000:
            from math import gcd
            g = gcd(fs, 16000)
            data = resample_poly(data, 16000 // g, fs // g).astype("float32")
        return data

    def embed(path):
        # 直接传 16k 波形数组，绕开 pipeline 内部的 sox 重采样；
        # output_emb=True 时返回 {'embs': ndarray[N, emb_size]}
        out = pipe([load_16k(path)], output_emb=True)
        return out["embs"][0]

    def cos(a, b):
        return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))

    # 预计算参考嵌入
    ref_emb = {}
    if pipe is not None:
        for spk in needed_speakers:
            if spk in speaker_refs:
                name, path = speaker_refs[spk]
                ref_emb[spk] = embed(path)
                print(f"参考嵌入: {name} ({os.path.basename(path)})")

    done = skipped = 0
    for jf, rec, need in todo:
        wav = rec["wav"]
        if not os.path.exists(wav):
            print(f"缺失音频: {wav}")
            skipped += 1
            continue
        try:
            results = {}
            if "tcf" in need:
                spk = rec.get("speaker_id")
                if spk not in ref_emb:
                    skipped += 1
                    continue
                e = embed(wav)
                results["tcf"] = round(cos(e, ref_emb[spk]), 4)
            if "wer" in need:
                res = wenet_model.transcribe(wav)
                text = res.text if hasattr(res, "text") else str(res)
                gt = normalize_text(rec.get("text", ""))
                hyp = normalize_text(text)
                w, wc = char_wer(gt, hyp)
                results["wer"] = round(w, 4)
                results["wcorr"] = round(wc, 4)
                results["asr_text"] = text
            rec.setdefault("mos", {})
            rec["mos"].update(results)
            json.dump(rec, open(jf, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            done += 1
            print(f"[{done}/{len(todo)}] {os.path.basename(jf)}: "
                  + " ".join(f"{k}={v}" for k, v in results.items()))
        except Exception as ex:
            print(f"失败 {os.path.basename(jf)}: {ex}")
            skipped += 1

    print(f"\n完成: {done}，跳过/失败: {skipped}")


if __name__ == "__main__":
    main()
