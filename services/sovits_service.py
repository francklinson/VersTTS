#!/usr/bin/env python3
"""
so-vits-svc 4.x 独立服务（歌声/音色转换 SVC + 训练）
使用 .venv 全局环境，运行在独立端口上（默认 8309）。
启动方式: ./start_server.sh start-sovits
日志文件: logs/services/sovits.log

推理（转换）:
  输入: 内容音频 source.wav + 模型名 + 模型内说话人名
  输出: 内容与 source 一致、音色为模型训练目标 的转换音频（44.1kHz）。
  与 seedvc/meanvc 的本质差异: 音色来自训练好的模型本身（模型即音色），
  不接受任意参考音频；主打歌声转换与高还原度角色音色。

训练:
  数据放 models/sovits/datasets/<训练名>/<说话人>/*.wav|mp3...
  POST /train/start 按 resample → filelist/config 渲染 → hubert/f0 特征 →
  train.py 四步串行拉起（subprocess, cwd=上游代码根），产出自动拷贝到
  models/sovits/<训练名>/ 供推理侧直接使用。

模型目录约定（推理侧注册表扫描）:
  models/sovits/<名称>/
    ├── G_*.pth            # 必需：训练产出的生成器
    ├── config.json        # 必需：与模型配套
    └── diffusion/         # 可选：浅层扩散
        ├── model_*.pt
        └── config.yaml

依赖注入（.venv site-packages 属 root 不可写）:
  lib/sovits_deps: fairseq 0.12.2（已打 py3.11 补丁，见 scripts/patch_sovits_deps.py）
    + bitarray/sacrebleu/... + tensorboard（训练）+ praat-parselmouth（pm F0）
  上游代码: archive/extracted/so-vits-svc（2023 年原版，不改上游，路径问题由
    本服务的薄封装解决）

懒加载 + 推理线程锁 + LRU 模型缓存 + 心跳注册 + 空闲卸载，与 meanvc_service 同构。
"""

import sys
import os

# 在导入任何模块之前：
# 1. 第三方依赖装在 lib/sovits_deps（.venv site-packages 属 root 不可写），需 sys.path 注入
# 2. 上游 so-vits-svc 代码根（inference/models/utils/cluster/modules/vencoder/diffusion/
#    vdecoder 顶层绝对导入）必须进 sys.path
# 3. 公共预训练权重放在 models/sovits/pretrain（上游默认写死 "pretrain/" 相对路径，
#    由本服务在拉起上游加载器时用绝对路径覆盖）
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv
SOVITS_DEPS = os.path.join(PROJECT_ROOT, "lib", "sovits_deps")
SOVITS_SRC = os.path.join(PROJECT_ROOT, "archive", "extracted", "so-vits-svc")
for _p in (SOVITS_DEPS, SOVITS_SRC):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import time
import json
import math
import glob
import re as _re_mod
import shutil
import signal
import asyncio
import gc
import threading
import subprocess
import traceback
from pathlib import Path
from collections import OrderedDict

import numpy as np
import torch
import torchaudio
import soundfile
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any
import logging

# torch 2.6+ 默认 weights_only=True；contentvec 是 2023 旧格式 checkpoint，
# 内嵌 fairseq Dictionary 对象。信任本地权重，显式放行。
from fairseq.data.dictionary import Dictionary as _FairseqDictionary
torch.serialization.add_safe_globals([_FairseqDictionary])

# ========== 日志配置（统一走 backend.logger_config）==========
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "sovits_service",
    os.path.join(SERVICES_LOG_DIR, 'sovits.log'),
)

# backend 包的 __init__ 会拉起 backend.main → setup_algorithm_paths() 把 GPT-SoVITS 等
# 路径插到 sys.path 最前，SOVITS_SRC 被挤到后面；且 `import utils` 一旦解析到
# GPT_SoVITS/utils.py 就缓存进 sys.modules，后续上游 models.py 取 f0_to_coarse 必错
# （与 Vevo 的 Amphion utils 遮蔽同型坑）。这里在 backend 导入完成后把 SOVITS_SRC
# 重新压回最前，并清掉可能已被错误缓存的上游同名顶层模块，确保之后首次 import 走上游代码。
for _p in (SOVITS_SRC, SOVITS_DEPS):
    if os.path.isdir(_p):
        while _p in sys.path:
            sys.path.remove(_p)
        sys.path.insert(0, _p)
for _m in ("utils", "models", "inference", "cluster", "modules", "vencoder",
           "vdecoder", "diffusion", "data_utils", "preprocess_flist_config",
           "preprocess_hubert_f0", "resample", "spkmix", "train", "train_diff"):
    sys.modules.pop(_m, None)

# ========== 路径与常量 ==========
MODELS_ROOT = os.path.join(PROJECT_ROOT, "models", "sovits")
DATASETS_ROOT = os.path.join(MODELS_ROOT, "datasets")
PRETRAIN_DIR = os.path.join(MODELS_ROOT, "pretrain")              # contentvec/rmvpe/fcpe/nsf_hifigan
BASE_MODEL_DIR = os.path.join(MODELS_ROOT, "pre_trained_model")   # 训练底模 G_0/D_0 [+ diffusion]
TRAIN_LOGS_DIR = os.path.join(SOVITS_SRC, "logs")                 # 上游 train.py 的 ./logs/<model>
TRAIN_DATASET_DIR = os.path.join(SOVITS_SRC, "dataset", "44k")    # 上游预处理的数据集目录

# 推理输出采样率跟随模型 config（通常 44100）
OUTPUT_SR = 44100

# 同驻显存的模型数上限（每个 ~1.5-2.5GB），超出按 LRU 卸载最久未用
MAX_LOADED_MODELS = int(os.environ.get("SOVITS_MAX_LOADED", "2"))

# 全局模型容器（懒加载 + LRU）
# OrderedDict[model_name -> dict(svc=Svc, last_used=float)]
_loaded_models: "OrderedDict[str, OrderedDict]" = OrderedDict()
last_used_time = None          # 整体最近使用时间（空闲卸载判定）
_train_last_used = None        # 训练流水线最近活动时间
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：加载/推理同步阻塞，直接在 async handler 中执行会阻塞事件循环，
# 导致并发 /health 健康检查超时（误报"服务未启动"）。用线程锁串行化「加载+推理」临界区，
# 整体放入 executor，事件循环不被阻塞。（与 meanvc_service 同构）
_infer_lock = threading.Lock()
_train_lock = threading.Lock()  # 训练流水线互斥（同时只允许一个训练任务）

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))   # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))

# ========== 训练状态机 ==========
_train_state: Dict[str, Any] = {
    "state": "idle",           # idle|preprocessing|training|done|failed
    "train_name": None,
    "current_step": None,      # 当前流水线步骤名
    "epoch": 0,
    "total_epochs": 0,
    "latest_checkpoint": None,
    "error": None,
    "started_at": None,
    "finished_at": None,
    "log_tail": "",
}
_train_process = None          # 当前训练 subprocess（train.py）
_train_pipeline_step = 0       # 流水线进度（0=resample 未开始）
_train_log_path = None


def _check_model_files():
    """启动期检查公共预训练权重齐备，缺失即拒绝启动（避免运行期才发现不可用）。"""
    required = [
        ("contentvec 编码器", os.path.join(PRETRAIN_DIR, "checkpoint_best_legacy_500.pt")),
        ("rmvpe F0", os.path.join(PRETRAIN_DIR, "rmvpe.pt")),
        ("fcpe F0", os.path.join(PRETRAIN_DIR, "fcpe.pt")),
        ("nsf_hifigan 声码器", os.path.join(PRETRAIN_DIR, "nsf_hifigan", "model")),
        ("nsf_hifigan config", os.path.join(PRETRAIN_DIR, "nsf_hifigan", "config.json")),
        ("训练底模 G_0", os.path.join(BASE_MODEL_DIR, "G_0.pth")),
        ("训练底模 D_0", os.path.join(BASE_MODEL_DIR, "D_0.pth")),
        ("扩散底模 model_0", os.path.join(BASE_MODEL_DIR, "diffusion", "model_0.pt")),
    ]
    missing = [f"{name}: {path}" for name, path in required if not os.path.exists(path)]
    if missing:
        raise FileNotFoundError("so-vits-svc 公共权重缺失:\n  " + "\n  ".join(missing))


# ========== 模型注册表（扫描 models/sovits/<名称>/）==========

def list_models() -> list:
    """扫描模型目录，返回可用于转换的模型列表。

    目录结构见模块顶部注释。datasets/pretrain/pre_trained_model 三个内部目录跳过。
    """
    models = []
    if not os.path.isdir(MODELS_ROOT):
        return models
    skip = {"datasets", "pretrain", "pre_trained_model"}
    for name in sorted(os.listdir(MODELS_ROOT)):
        d = os.path.join(MODELS_ROOT, name)
        if not os.path.isdir(d) or name in skip:
            continue
        g_files = sorted(glob.glob(os.path.join(d, "G_*.pth")),
                         key=lambda p: int(re_digits(os.path.basename(p)) or 0))
        cfg = os.path.join(d, "config.json")
        if not g_files or not os.path.exists(cfg):
            logger.debug(f"【sovits】目录 {name} 缺少 G_*.pth 或 config.json，跳过")
            continue
        info = {
            "name": name,
            "g_path": g_files[-1],           # 取迭代数最大的
            "config_path": cfg,
            "diffusion": os.path.exists(os.path.join(d, "diffusion", "config.yaml")),
            "speakers": _read_speakers(cfg),
        }
        models.append(info)
    return models


def re_digits(s: str) -> Optional[int]:
    """从 'G_123400.pth' 提取 123400；无数字返回 None。"""
    m = _re_mod.search(r"(\d+)", s)
    return int(m.group(1)) if m else None


def _read_speakers(config_path: str) -> list:
    """说话人名单来自 config.json 的 spk 字段（一个模型可含多个说话人）。"""
    try:
        with open(config_path) as f:
            cfg = json.load(f)
        spk = cfg.get("spk", {})
        return list(spk.keys()) if isinstance(spk, dict) else []
    except Exception as e:
        logger.warning(f"【sovits】读取说话人失败 {config_path}: {e}")
        return []


def find_model(name: str) -> Optional[dict]:
    for m in list_models():
        if m["name"] == name:
            return m
    return None


# ========== 推理引擎（上游 Svc 类的薄封装，绝对路径注入）==========

def _load_svc(model_info: dict):
    """构建上游 inference.infer_tool.Svc 实例。

    上游组件多处用写死的相对路径 "pretrain/..." 加载（contentvec/rmvpe/fcpe/
    nsf_hifigan），调用方（_convert_sync / get_loaded_model 路径）必须已 chdir
    到上游根（archive/extracted/so-vits-svc/pretrain 是指向 models/sovits/
    pretrain 的符号链接）。
    """
    from inference.infer_tool import Svc

    diffusion_model_path = ""
    diffusion_config_path = ""
    if model_info["diffusion"]:
        dd = os.path.join(os.path.dirname(model_info["g_path"]), "diffusion")
        dm = sorted(glob.glob(os.path.join(dd, "model_*.pt")),
                    key=lambda p: re_digits(os.path.basename(p)) or 0)
        if dm:
            diffusion_model_path = dm[-1]
            diffusion_config_path = os.path.join(dd, "config.yaml")

    return Svc(
        net_g_path=model_info["g_path"],
        config_path=model_info["config_path"],
        device=None,                                  # 自动 cuda/cpu
        cluster_model_path="",                        # 聚类/特征检索未集成
        nsf_hifigan_enhance=False,                    # 浅扩散模式下被上游禁用
        diffusion_model_path=diffusion_model_path,
        diffusion_config_path=diffusion_config_path,
        shallow_diffusion=bool(diffusion_model_path),
        only_diffusion=False,
        spk_mix_enable=False,
        feature_retrieval=False,
    )


def get_loaded_model(model_name: str, model_info: dict):
    """取已加载模型；未加载则现场加载并纳入 LRU 缓存。

    调用方必须持有 _infer_lock（同步上下文）。
    加载前动态选卡：外部进程可能占满启动时分配的原卡。
    """
    global last_used_time, _gpu_id
    ent = _loaded_models.get(model_name)
    if ent is not None:
        ent["last_used"] = time.time()
        _loaded_models.move_to_end(model_name)
        last_used_time = time.time()
        return ent["svc"]

    if IS_WORKER:
        # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
        # 进程内唯一可见卡即选中卡，不再自行选卡
        _gpu_id = os.environ.get("GPU_ID", "0")
    else:
        # 动态选卡（懒加载时各卡空闲情况可能已变化）
        from backend.core.gpu_picker import ensure_gpu_for_load
        new_gpu = ensure_gpu_for_load("sovits", 3000)
        if new_gpu is None:
            raise RuntimeError("所有候选 GPU 显存不足（≥3000MB），无法加载模型")
        _gpu_id = str(new_gpu)

    logger.info(f"【sovits】加载模型 {model_name}: {model_info['g_path']}")
    _t0 = time.time()
    svc = _load_svc(model_info)
    _loaded_models[model_name] = {"svc": svc, "last_used": time.time()}
    _loaded_models.move_to_end(model_name)
    last_used_time = time.time()
    logger.info(f"【sovits】模型 {model_name} 加载完成 | GPU: {_gpu_id} | 耗时 {time.time() - _t0:.2f}s")

    # LRU 驱逐：超上限卸载最久未用的（当前刚加载的排最后不会被选中）
    while len(_loaded_models) > MAX_LOADED_MODELS:
        victim, vent = _loaded_models.popitem(last=False)
        logger.info(f"【sovits】LRU 卸载模型 {victim}")
        del vent
        from backend.core.gpu_picker import purge_gpu_caches
        purge_gpu_caches()
    return svc


def unload_all_models():
    """卸载全部推理模型，释放显存。

    与推理互斥：在 _infer_lock 保护下卸载，避免空闲检查/手动卸载与正在进行的
    推理并发操作同一模型实例导致 CUDA 竞态。"""
    global last_used_time
    with _infer_lock:
        # 早退陷阱修复：无模型也执行缓存清扫（僵尸缓存自愈）
        from backend.core.gpu_picker import purge_gpu_caches
        if not _loaded_models:
            purge_gpu_caches()
            return
        logger.info(f"【sovits】正在卸载全部模型（{len(_loaded_models)} 个）...")
        _loaded_models.clear()
        last_used_time = None
        from backend.core.gpu_picker import purge_gpu_caches
        purge_gpu_caches()


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


@torch.inference_mode()
def _convert_sync(source_path: str, model_name: str, speaker: str,
                  trans: int, f0_predictor: str, auto_predict_f0: bool,
                  shallow_diffusion: bool, k_step: int, second_encoding: bool,
                  slice_db: int, noice_scale: float):
    """同步执行一次歌声转换（调用上游 Svc.slice_inference）。

    上游组件多处用写死的相对路径 "pretrain/..." 懒加载（rmvpe/fcpe 在首次
    推理时才实例化），故整个「加载+推理」全程 chdir 到上游根（受 _infer_lock
    串行保护，chdir 影响面受控）。
    """
    model_info = find_model(model_name)
    if model_info is None:
        raise FileNotFoundError(f"模型不存在: {model_name}（检查 models/sovits/<名称>/）")

    if speaker not in model_info["speakers"]:
        raise ValueError(f"说话人 {speaker} 不在模型 {model_name} 的说话人列表 "
                         f"{model_info['speakers']} 内")

    # 浅扩散开关容错：模型没带扩散组件时强制关闭
    if shallow_diffusion and not model_info["diffusion"]:
        logger.warning(f"【sovits】模型 {model_name} 无扩散组件，忽略 shallow_diffusion")
        shallow_diffusion = False
    if shallow_diffusion:
        k_step = max(1, min(int(k_step), 100))
    else:
        k_step, second_encoding = 100, False

    prev_cwd = os.getcwd()
    os.chdir(SOVITS_SRC)
    try:
        svc = get_loaded_model(model_name, model_info)
        _touch_last_used()
        audio = svc.slice_inference(
            raw_audio_path=source_path,
            spk=speaker,
            tran=float(trans),
            slice_db=int(slice_db),
            cluster_infer_ratio=0,
            auto_predict_f0=bool(auto_predict_f0),
            noice_scale=float(noice_scale),
            pad_seconds=0.5,
            clip_seconds=0,
            lg_num=0,
            lgr_num=0.75,
            f0_predictor=f0_predictor,
            enhancer_adaptive_key=0,
            cr_threshold=0.05,
            k_step=int(k_step),
            use_spk_mix=False,
            second_encoding=bool(second_encoding),
            loudness_envelope_adjustment=1,
        )
    finally:
        os.chdir(prev_cwd)
    return np.asarray(audio), svc.target_sample


# ========== 训练流水线 ==========

def _write_train_config(train_name: str, epochs: int, batch_size: int, fp16: bool):
    """训练前置：确认上游 logs/<train_name> 目录存在并放入底模与训练超参。

    preprocess_flist_config.py 会渲染 configs/config.json（上游 train.py 默认读它），
    本函数在其渲染结果上再覆盖训练参数，并把底模拷进去（train.py 从
    logs/<model>/G_*.pth 断点续训，无 checkpoint 时从 G_0/D_0 开始）。
    """
    model_dir = os.path.join(TRAIN_LOGS_DIR, train_name)
    os.makedirs(model_dir, exist_ok=True)
    # 底模拷入（幂等：已有任意 G_*.pth 视为已有进度，不覆盖）
    if not glob.glob(os.path.join(model_dir, "G_*.pth")):
        shutil.copy2(os.path.join(BASE_MODEL_DIR, "G_0.pth"),
                     os.path.join(model_dir, "G_0.pth"))
        shutil.copy2(os.path.join(BASE_MODEL_DIR, "D_0.pth"),
                     os.path.join(model_dir, "D_0.pth"))

    cfg_path = os.path.join(SOVITS_SRC, "configs", "config.json")
    if not os.path.exists(cfg_path):
        raise FileNotFoundError("configs/config.json 未生成——preprocess_flist_config 步骤失败")
    with open(cfg_path) as f:
        cfg = json.load(f)
    cfg["train"]["epochs"] = int(epochs)
    cfg["train"]["batch_size"] = int(batch_size)
    cfg["train"]["fp16_run"] = bool(fp16)
    cfg["train"]["vol_aug"] = False
    with open(cfg_path, "w") as f:
        json.dump(cfg, f, indent=2)
    return cfg_path


def _train_step_env():
    """训练子进程环境：PYTHONPATH 注入上游代码 + 依赖 + sitepatch。

    sitepatch/sitecustomize.py 在子进程解释器启动时自动 add_safe_globals
    （contentvec 旧格式 checkpoint 的 fairseq Dictionary 放行），该设置
    不跨进程，必须在每个子进程内各自完成。
    """
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([
        os.path.join(SOVITS_DEPS, "sitepatch"), SOVITS_DEPS, SOVITS_SRC])
    return env


def _run_pipeline_step(cmd: list, step_name: str, log_file: str):
    """串行执行一步训练流水线 subprocess，失败抛异常。"""
    global _train_state
    env = _train_step_env()
    logger.info(f"【sovits 训练】{step_name}: {' '.join(cmd)}")
    _train_state["current_step"] = step_name
    with open(log_file, "a") as lf:
        proc = subprocess.run(cmd, cwd=SOVITS_SRC, env=env, stdout=lf, stderr=subprocess.STDOUT)
    if proc.returncode != 0:
        raise RuntimeError(f"训练流水线步骤 {step_name} 失败（退出码 {proc.returncode}），详见 {log_file}")


def _prepare_dataset(src_dataset: str):
    """训练数据集就位：任意格式 → wav（librosa/soundfile 转换）→ 上游 dataset/44k。

    上游 resample.py 只认 .wav（'.wav' in path 硬判断），而用户可能上传
    mp3/m4a/flac；本函数统一转成 44.1kHz 单声道 wav 并做峰值归一化，
    之后再跑上游 resample.py 就只是规范校验（幂等）。
    目录结构 <说话人>/*.wav 与上游约定一致。
    """
    import librosa
    _train_state["current_step"] = "prepare_dataset"
    if os.path.isdir(TRAIN_DATASET_DIR):
        shutil.rmtree(TRAIN_DATASET_DIR)
    if not any(os.scandir(src_dataset)):
        raise FileNotFoundError(f"训练数据集为空: {src_dataset}")
    n_files = 0
    for speaker in os.listdir(src_dataset):
        spk_src = os.path.join(src_dataset, speaker)
        if not os.path.isdir(spk_src):
            continue
        spk_dst = os.path.join(TRAIN_DATASET_DIR, speaker)
        os.makedirs(spk_dst, exist_ok=True)
        for fname in os.listdir(spk_src):
            fpath = os.path.join(spk_src, fname)
            if not os.path.isfile(fpath):
                continue
            base, _ = os.path.splitext(fname)
            dst_path = os.path.join(spk_dst, base + ".wav")
            wav, sr = librosa.load(fpath, sr=44100, mono=True)
            peak = np.abs(wav).max()
            if peak > 1.0:
                wav = wav / peak
            soundfile.write(dst_path, wav, 44100)
            n_files += 1
    if n_files == 0:
        raise FileNotFoundError(f"训练数据集中没有任何音频文件: {src_dataset}")
    logger.info(f"【sovits 训练】数据集就位: {n_files} 个 wav → {TRAIN_DATASET_DIR}")


def _train_pipeline(train_name: str, epochs: int, batch_size: int,
                    fp16: bool, use_diffusion: bool, f0_predictor: str):
    """完整训练流水线（同步函数，由 train_start 放入线程池执行）。

    prepare_dataset → resample（44.1k 规范化，幂等）→ preprocess_flist_config
    （渲染 config）→ preprocess_hubert_f0（提特征，幂等可续）→ train.py（主模型）。
    可选追加 train_diff.py（浅扩散）。完成后把产出拷到 models/sovits/<train_name>/。
    """
    global _train_state, _train_process, _train_log_path

    src_dataset = os.path.join(DATASETS_ROOT, train_name)
    model_dir = os.path.join(TRAIN_LOGS_DIR, train_name)
    pipeline_log = os.path.join(model_dir, "pipeline.log")
    os.makedirs(model_dir, exist_ok=True)
    _train_log_path = os.path.join(model_dir, "train.log")

    py = sys.executable
    try:
        with open(pipeline_log, "a") as lf:
            lf.write(f"\n===== 训练 {train_name} 开始 {time.strftime('%F %T')} =====\n")

        # 0) 数据集就位（任意格式 → 44.1k wav → 上游 dataset/44k）
        _prepare_dataset(src_dataset)

        # 1) 上游规范化：静音裁剪 + 峰值归一化（输入已是 44.1k wav，幂等）
        _run_pipeline_step(
            [py, "resample.py", "--skip_loudnorm",
             "--in_dir", "dataset/44k", "--out_dir2", "dataset/44k"],
            "resample", pipeline_log)

        # 2) 渲染 filelist + config.json/diffusion.yaml（含说话人字典自动生成）
        #    （上游只 open 不 makedirs，filelists/ 目录需先建好）
        os.makedirs(os.path.join(SOVITS_SRC, "filelists"), exist_ok=True)
        _run_pipeline_step(
            [py, "preprocess_flist_config.py", "--speech_encoder", "vec768l12"],
            "preprocess_flist_config", pipeline_log)

        # 3) 覆盖训练超参 + 底模就位
        _write_train_config(train_name, epochs, batch_size, fp16)

        # 4) 提取 contentvec 特征 / F0 / 频谱（幂等，断点续跑跳过已有文件）
        hubert_cmd = [py, "preprocess_hubert_f0.py",
                      "--f0_predictor", f0_predictor, "--num_processes", "1"]
        if use_diffusion:
            hubert_cmd.append("--use_diff")
        _run_pipeline_step(hubert_cmd, "preprocess_hubert_f0", pipeline_log)

        # 5) 主模型训练（长跑步骤；单独跟踪进程以便 stop）
        _train_state["state"] = "training"
        _train_state["current_step"] = "training"
        _train_state["total_epochs"] = int(epochs)
        env = _train_step_env()
        with open(pipeline_log, "a") as lf:
            lf.write(f"\n>>> train.py -m logs/{train_name}\n")
        _train_process = subprocess.Popen(
            [py, "train.py", "-c", "configs/config.json", "-m", train_name],
            cwd=SOVITS_SRC, env=env,
            stdout=open(_train_log_path, "a"), stderr=subprocess.STDOUT,
            start_new_session=True)   # 独立进程组，便于整组终止
        rc = _train_process.wait()
        if rc != 0:
            raise RuntimeError(f"train.py 失败（退出码 {rc}），详见 {_train_log_path}")

        # 6) 可选：浅扩散模型训练
        if use_diffusion:
            _train_state["state"] = "training_diffusion"
            _train_state["current_step"] = "training_diffusion"
            diff_cfg = os.path.join(SOVITS_SRC, "configs", "diffusion.yaml")
            # 扩散底模拷入 logs/<name>/diffusion
            os.makedirs(os.path.join(model_dir, "diffusion"), exist_ok=True)
            if not glob.glob(os.path.join(model_dir, "diffusion", "model_*.pt")):
                shutil.copy2(os.path.join(BASE_MODEL_DIR, "diffusion", "model_0.pt"),
                             os.path.join(model_dir, "diffusion", "model_0.pt"))
            _run_pipeline_step(
                [py, "train_diff.py", "-c", diff_cfg],
                "train_diff", pipeline_log)

        # 7) 产出拷贝到推理侧模型目录（取迭代数最大的 G）
        dest = os.path.join(MODELS_ROOT, train_name)
        os.makedirs(dest, exist_ok=True)
        g_final = sorted(glob.glob(os.path.join(model_dir, "G_*.pth")),
                         key=lambda p: re_digits(os.path.basename(p)) or 0)[-1]
        shutil.copy2(g_final, os.path.join(dest, os.path.basename(g_final)))
        shutil.copy2(os.path.join(SOVITS_SRC, "configs", "config.json"),
                     os.path.join(dest, "config.json"))
        if use_diffusion:
            ddest = os.path.join(dest, "diffusion")
            os.makedirs(ddest, exist_ok=True)
            dm = sorted(glob.glob(os.path.join(model_dir, "diffusion", "model_*.pt")),
                        key=lambda p: re_digits(os.path.basename(p)) or 0)[-1]
            shutil.copy2(dm, os.path.join(ddest, os.path.basename(dm)))
            shutil.copy2(os.path.join(SOVITS_SRC, "configs", "diffusion.yaml"),
                         os.path.join(ddest, "config.yaml"))

        _train_state["state"] = "done"
        _train_state["latest_checkpoint"] = os.path.basename(g_final)
        _train_state["finished_at"] = time.time()
        logger.info(f"【sovits 训练】{train_name} 完成，产出已拷贝到 {dest}")

    except Exception as e:
        _train_state["state"] = "failed"
        _train_state["error"] = f"{type(e).__name__}: {e}"
        logger.error(f"【sovits 训练】失败: {e}")
        logger.error(traceback.format_exc())
    finally:
        _train_process = None
        global _train_last_used
        _train_last_used = time.time()


def _parse_train_log_tail(train_name: str, max_lines: int = 30) -> Dict[str, Any]:
    """从 train.log 尾部解析最新 epoch/loss，供 /train/status 轮询展示。"""
    log_path = os.path.join(TRAIN_LOGS_DIR, train_name, "train.log")
    out = {"epoch": _train_state.get("epoch", 0), "log_tail": "", "loss": None}
    if not os.path.exists(log_path):
        return out
    try:
        with open(log_path, "rb") as f:
            f.seek(0, 2)                     # EOF
            f.seek(max(0, f.tell() - 32 * 1024))
            tail = f.read().decode(errors="replace")
        lines = [l for l in tail.splitlines() if l.strip()]
        out["log_tail"] = "\n".join(lines[-max_lines:])
        for line in reversed(lines):
            # 上游 train.py 日志格式（utils.get_logger，tab 分隔）:
            #   "Train Epoch: 12 [34%]"
            #   "Losses: [1.23, 4.56, ...], step: 3400, lr: 0.0001, reference_loss: tensor(...)"
            #   "====> Epoch: 12, cost 45 s"
            m = _re_mod.search(r"Train Epoch:\s*(\d+)", line) \
                or _re_mod.search(r"====>\s*Epoch:\s*(\d+)", line)
            if m:
                out["epoch"] = int(m.group(1))
                break
        for line in reversed(lines):
            lm = _re_mod.search(r"reference_loss:\s*tensor\(([\d.eE+-]+)", line) \
                or _re_mod.search(r"reference_loss:\s*([\d.]+)", line)
            if lm:
                out["loss"] = float(lm.group(1))
                break
    except Exception as e:
        logger.debug(f"【sovits 训练】解析日志失败: {e}")
    return out


def _stop_train_process():
    """终止训练进程组（start_new_session=True 使其自成进程组）。"""
    global _train_process
    if _train_process is None:
        return
    try:
        os.killpg(os.getpgid(_train_process.pid), signal.SIGTERM)
        logger.info(f"【sovits 训练】已发送 SIGTERM 到进程组 pid={_train_process.pid}")
        try:
            _train_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(_train_process.pid), signal.SIGKILL)
            _train_process.wait(timeout=10)
    except Exception as e:
        logger.warning(f"【sovits 训练】终止进程异常: {e}")
    finally:
        _train_process = None


# ========== 心跳与空闲管理（与 meanvc 同构）==========


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _gpu_id, _main_service_url
    _gpu_id = os.environ.get("GPU_ID", "0")
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    # 启动期检查公共权重齐备（缺失直接崩，由 start_server.sh 报告）
    _check_model_files()

    if IS_WORKER:
        # worker 模式：注册/心跳/空闲卸载全由 supervisor 负责；
        # 训练态在本进程内存里，进程被杀即训练终止——训练期间
        # supervisor 的 guard_unload 会拒绝杀 worker（见文件尾）。
        yield
        _stop_train_process()
        unload_all_models()
        return

    return


app = FastAPI(title="so-vits-svc 歌声转换独立服务", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model_loaded": bool(_loaded_models),
        "loaded_models": list(_loaded_models.keys()),
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "train_state": _train_state["state"],
        "gpu_id": _gpu_id,
    }


# ========== 推理端点 ==========

@app.get("/models")
async def get_models():
    """模型注册表：扫描 models/sovits/<名称>/，供前端下拉。"""
    models = list_models()
    return {"success": True, "models": [
        {"name": m["name"], "speakers": m["speakers"], "diffusion": m["diffusion"]}
        for m in models
    ]}


@app.post("/convert")
async def voice_convert(
        source_audio: str = Form(..., description="内容音频路径（要转换的源音频）"),
        model_name: str = Form(..., description="模型名（models/sovits/<名称>/）"),
        speaker: str = Form(..., description="模型内说话人名"),
        trans: int = Form(0, description="变调（半音，-12~+12）"),
        f0_predictor: str = Form("rmvpe", description="F0 预测器 rmvpe|pm|fcpe"),
        auto_predict_f0: bool = Form(False, description="自动音高预测（语音转换开/歌声转换关）"),
        shallow_diffusion: bool = Form(False, description="浅层扩散（模型需含 diffusion 组件）"),
        k_step: int = Form(100, description="浅扩散步数 1-100"),
        second_encoding: bool = Form(False, description="二次编码（玄学选项）"),
        slice_db: int = Form(-40, description="切片阈值 dB"),
        noice_scale: float = Form(0.4, description="噪音级别"),
):
    """执行一次歌声转换：source 内容 + 模型音色 → 转换音频。"""
    import time as _time
    _t0 = _time.time()

    if not source_audio or not os.path.exists(source_audio):
        raise HTTPException(status_code=400, detail=f"内容音频不存在: {source_audio}")

    # 参数容错
    trans = max(-24, min(int(trans), 24))
    f0_predictor = f0_predictor if f0_predictor in ("rmvpe", "pm", "fcpe", "dio", "harvest", "crepe") else "rmvpe"

    logger.info(f"【sovits 请求】source={source_audio} | model={model_name} | speaker={speaker} | "
                f"trans={trans} f0p={f0_predictor} auto_f0={auto_predict_f0} "
                f"shallow_diff={shallow_diffusion} k_step={k_step}")

    # 训练进行中拒绝推理（共用 GPU，显存冲突）
    if _train_state["state"] in ("preprocessing", "training", "training_diffusion"):
        raise HTTPException(status_code=503, detail="训练任务进行中，推理暂不可用（共用 GPU）")

    try:
        loop = asyncio.get_running_loop()

        def _run():
            # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            with _infer_lock:
                return _convert_sync(source_audio, model_name, speaker, trans,
                                     f0_predictor, auto_predict_f0, shallow_diffusion,
                                     k_step, second_encoding, slice_db, noice_scale)

        audio, sr = await loop.run_in_executor(None, _run)
        _t_gen_end = _time.time()

        # 保存临时文件（主服务取回后落地 outputs 并删除）
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/sovits_{timestamp}.wav"
        soundfile.write(output_path, audio, sr)
        _t_save_end = _time.time()

        duration = len(audio) / sr
        logger.info(f"【sovits 完成】输出: {output_path} | 时长: {duration:.2f}s | "
                    f"推理={(_t_gen_end - _t0):.2f}s 保存={(_t_save_end - _t_gen_end):.2f}s "
                    f"总={(_t_save_end - _t0):.2f}s")

        return {"success": True, "audio_path": output_path, "sample_rate": sr,
                "duration": round(duration, 2)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"【sovits 异常】{type(e).__name__}: {e}")
        logger.error(f"【错误堆栈】\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {str(e)}")


@app.post("/model/unload")
async def model_unload():
    if not _loaded_models:
        return {"success": True, "message": "无模型加载"}
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, unload_all_models)
    return {"success": True, "message": "已卸载全部模型"}


@app.get("/model/status")
async def model_status():
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    idle_seconds = int(time.time() - last_used_time) if last_used_time else None
    return {
        "service_id": "sovits",
        "model_loaded": bool(_loaded_models),
        "loaded_models": list(_loaded_models.keys()),
        "vram_used_mb": vram_mb,
        "last_used_time": last_used_time,
        "idle_seconds": idle_seconds,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


# ========== 训练端点 ==========

@app.post("/train/start")
async def train_start(
        train_name: str = Form(..., description="训练名（同时是产出模型名与数据集目录名）"),
        epochs: int = Form(200, description="训练轮数"),
        batch_size: int = Form(6, description="批大小（4090 建议 6）"),
        fp16: bool = Form(True, description="混合精度"),
        use_diffusion: bool = Form(False, description="是否同时训练浅扩散模型"),
        f0_predictor: str = Form("rmvpe", description="预处理 F0 预测器"),
        resume: bool = Form(False, description="续训（跳过已完成预处理）"),
):
    """启动完整训练流水线（后台异步执行，状态走 GET /train/status 轮询）。"""
    global _train_state, _train_last_used

    if not train_name or not train_name.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="训练名仅允许字母数字-_（将用作目录名）")
    if _train_state["state"] in ("preprocessing", "training", "training_diffusion"):
        raise HTTPException(status_code=409, detail=f"已有训练任务进行中: {_train_state['train_name']}")
    src_dataset = os.path.join(DATASETS_ROOT, train_name)
    if not os.path.isdir(src_dataset) or not any(os.scandir(src_dataset)):
        raise HTTPException(status_code=400, detail=f"训练数据集不存在或为空: {src_dataset}（先经 /tts/sovits/train/upload 上传）")

    # 训练与推理共用 GPU：启动训练前卸载全部推理模型释放显存
    unload_all_models()

    _train_state = {
        "state": "preprocessing",
        "train_name": train_name,
        "current_step": None,
        "epoch": 0,
        "total_epochs": int(epochs),
        "latest_checkpoint": None,
        "error": None,
        "started_at": time.time(),
        "finished_at": None,
        "log_tail": "",
    }
    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, _train_pipeline,
                         train_name, int(epochs), int(batch_size), bool(fp16),
                         bool(use_diffusion), f0_predictor)
    return {"success": True, "message": f"训练 {train_name} 已启动", "state": _train_state}


@app.post("/train/stop")
async def train_stop():
    """停止当前训练（保留 checkpoint，下次 start 走断点续训）。"""
    if _train_state["state"] not in ("preprocessing", "training", "training_diffusion"):
        return {"success": True, "message": "无进行中的训练任务"}
    _stop_train_process()
    _train_state["state"] = "failed" if _train_state["state"] == "preprocessing" else "idle"
    _train_state["error"] = "用户手动停止"
    _train_state["finished_at"] = time.time()
    return {"success": True, "message": "已停止训练（进度保留，可断点续训）"}


@app.post("/train/resume")
async def train_resume(
        train_name: str = Form(...),
        epochs: int = Form(200),
        batch_size: int = Form(6),
        fp16: bool = Form(True),
        use_diffusion: bool = Form(False),
        f0_predictor: str = Form("rmvpe"),
):
    """续训 = start（预处理幂等：特征文件已存在自动跳过，train.py 自动加载最新 checkpoint）。"""
    return await train_start(train_name, epochs, batch_size, fp16, use_diffusion, f0_predictor, resume=True)


@app.get("/train/status")
async def train_status():
    """训练状态轮询端点。"""
    state = dict(_train_state)
    if state["state"] in ("training", "training_diffusion") and state.get("train_name"):
        parsed = _parse_train_log_tail(state["train_name"])
        state["epoch"] = parsed["epoch"]
        state["loss"] = parsed.get("loss")
        state["log_tail"] = parsed["log_tail"]
        # 进程已死但状态还是 training → 标记 failed
        if _train_process is None or _train_process.poll() is not None:
            rc = _train_process.returncode if _train_process else None
            if rc not in (0, None):
                state["state"] = "failed"
                state["error"] = f"训练进程异常退出（退出码 {rc}）"
            elif state["state"] == "training":
                # train.py 正常退出但流水线线程还没走到 done —— 由流水线线程收尾，
                # 这里如实报告仍在跑的流水线步骤
                pass
    return {"success": True, "train": state}


@app.get("/train/datasets")
async def list_datasets():
    """已上传训练数据集列表。"""
    result = []
    if os.path.isdir(DATASETS_ROOT):
        for name in sorted(os.listdir(DATASETS_ROOT)):
            d = os.path.join(DATASETS_ROOT, name)
            if os.path.isdir(d):
                n_files = sum(len(files) for _, _, files in os.walk(d))
                speakers = [x for x in os.listdir(d)
                            if os.path.isdir(os.path.join(d, x))]
                result.append({"name": name, "speakers": speakers, "files": n_files})
    return {"success": True, "datasets": result}


def _make_training_guard(worker_proc):
    """构造 supervisor 的 guard_unload 回调：worker 内训练是否进行中。

    训练进行中绝不杀 worker——训练态在 worker 内存里，训练子进程
    （train.py）也在 worker 的进程组内，杀 worker = 杀训练。
    worker 未跑时自然无训练，返回 False（照常空闲卸载）。
    """

    def _guard() -> bool:
        if not worker_proc.alive():
            return False
        import requests
        try:
            r = requests.get(
                f"http://127.0.0.1:{worker_proc.port}/train/status", timeout=5)
            st = r.json().get("state", "idle")
            return st in ("preprocessing", "training", "training_diffusion")
        except Exception:
            # worker 挂起/无响应时保守放行卸载（避免永不释放）
            return False

    return _guard


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑（推理 + 训练）已在上方定义完毕，直接起服务
        host = os.environ.get("SOVITS_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【sovits worker】启动 | {host}:{port}")
        uvicorn.run(app, host=host, port=port)
    else:
        # ============================================================================
        # 子进程隔离改造（fcosyvoice 模式）：
        #   默认入口 = supervisor（8309 不变，不碰 CUDA，~0 显存），
        #              懒加载时选卡 + spawn worker（动态端口），空闲超时
        #              杀 worker——但训练进行中绝不杀（guard_unload）。
        # ============================================================================
        from backend.core.service_supervisor import WorkerProc, build_supervisor_app

        worker = WorkerProc(
            service_name="sovits",
            script_path=os.path.abspath(__file__),
            needed_mb=3000,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/convert", "/train/start", "/train/stop",
                         "/train/resume"],
            get_proxy_paths=["/models", "/train/status", "/train/datasets"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
            guard_unload=_make_training_guard(worker),
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("SOVITS_PORT", "8309"))
        host = os.environ.get("SOVITS_HOST", "127.0.0.1")
        port = int(os.environ.get("SOVITS_PORT", "8309"))
        logger.info(f"【sovits supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
