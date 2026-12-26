#!/usr/bin/env python3
"""Seed-VC 冒烟测试：男声→女声 真实转换，验证全链路可跑通。

不启动 HTTP 服务，直接 import seedvc_service 的同步函数。
用法: python scripts/smoke_seedvc.py [source.wav] [target.wav]
"""

import sys
import os
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

# 选一张空闲显存的卡（测试期不与运行中服务抢卡）
# audit.log 属 root（生产服务由 root 起），本测试进程无权写——把日志目录指到 /tmp
os.environ.setdefault("LOGS_DIR", "/tmp/verstts_smoke_logs")
# 评审 2567603 高危：原实现先 import torch 再设 CUDA_VISIBLE_DEVICES——
# CUDA 已初始化后设置该变量无效，选卡逻辑落空。改为先查 nvidia-smi 选卡
# （不触发 CUDA 初始化），再设变量后 import torch。
import subprocess
# 评审复检第 7 项：无 nvidia-smi 环境直接崩溃——捕获异常回退 GPU0
try:
    _free_out = subprocess.run(
        ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=5).stdout.strip().splitlines()
except (FileNotFoundError, subprocess.TimeoutExpired):
    _free_out = []
free_gpu = 0
best_free = -1
for i, line in enumerate(_free_out):
    try:
        free = int(line.strip())
    except ValueError:
        continue
    print(f"GPU {i}: free {free}MB")
    if free > best_free:
        best_free = free
        free_gpu = i
os.environ["CUDA_VISIBLE_DEVICES"] = str(free_gpu)
print(f"选择 GPU {free_gpu}（空闲 {best_free}MB）")
import torch

from seedvc_service import _check_model_files, _convert_sync  # noqa: E402 (在环境变量设置后导入)

_check_model_files()
print("[1/2] 模型文件检查通过")

source = sys.argv[1] if len(sys.argv) > 1 else "speakers/speaker_1778225851_男声1.wav"
target = sys.argv[2] if len(sys.argv) > 2 else "speakers/speaker_1778305781_女声1.wav"
print(f"[2/2] 开始转换: {source} → {target}")

t0 = time.time()
vc_wave, sr = _convert_sync(source, target, diffusion_steps=30,
                            length_adjust=1.0, inference_cfg_rate=0.7)
t1 = time.time()

out = "/tmp/seedvc_smoke.wav"
import torchaudio
torchaudio.save(out, vc_wave.cpu(), sr)

import numpy as np
audio = vc_wave.numpy().squeeze()
dur = len(audio) / sr
rms = float(np.sqrt(np.mean(audio ** 2)))
peak = float(np.abs(audio).max())
print(f"输出: {out}")
print(f"采样率: {sr} | 时长: {dur:.2f}s | RMS: {rms:.4f} | 峰值: {peak:.4f} | 总耗时: {t1 - t0:.2f}s")

src_dur = torchaudio.info(source).num_frames / torchaudio.info(source).sample_rate
print(f"源音频时长: {src_dur:.2f}s（输出应接近）")
assert dur > 1.0, "输出时长异常"
assert rms > 0.005, "输出接近静音"
assert peak > 0.05, "输出峰值过低"
print("✅ 冒烟测试通过")
