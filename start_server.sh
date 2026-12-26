#!/bin/bash
#
# VersTTS 服务管理脚本
# 支持 start | stop | restart | status
# 使用 .venv 虚拟环境
#

set -e

# 获取脚本所在目录（项目根目录）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PATH="$SCRIPT_DIR/.venv"
PID_FILE="$SCRIPT_DIR/run/server.pid"
# 主进程日志：app.log 由 Python logger 写（含 uvicorn 日志）；stdout 仅收早期崩溃
LOG_FILE="$SCRIPT_DIR/logs/main/app.log"
LOG_STDOUT_FILE="$SCRIPT_DIR/logs/main/app.log.stdout"
ENV_FILE="$SCRIPT_DIR/.env.offline"
# JWT 签名密钥持久化文件（评审 #153：禁止使用源码内默认密钥，未注入即拒启）。
# 启动时若环境变量未注入，则从该文件读取；文件不存在时自动生成 64 字节随机密钥并写入（权限 600）。
# 该文件含敏感凭据，已在 .gitignore 排除，切勿入库。
JWT_SECRET_FILE="$SCRIPT_DIR/.jwt_secret"

# 服务配置
HOST="0.0.0.0"
PORT="8006"

# GPU 配置（使用 CUDA_VISIBLE_DEVICES 分配不同显卡）
# 格式: "auto"(动态选择最空的卡) / "0" / "1" / "0,1" 等
#
# 动态分配策略（8×RTX 4090，共享环境）：
# 默认 "auto" —— 启动时调用 pick_gpu 探测各卡空闲显存，为每个服务选当前最空的卡，
# 并避开本次启动已分配的卡。这样无需关心其他用户/项目此刻占用了哪些卡。
# 如需钉死某卡（如调试），export MAIN_GPU=2 即可，设为具体数字则跳过自动选择。
#
# 主进程承载 8 个懒加载本地引擎（main 组串行、按需 LRU 互挤），需较大显存余量。
# 各子服务模型大小不一，按需设置最小空闲阈值（见下方 resolve_gpu 调用）。
# 主服务 GPU 配置
MAIN_GPU="${MAIN_GPU:-auto}"
# OmniVoice 独立服务 GPU 配置
OMNIVOICE_GPU="${OMNIVOICE_GPU:-auto}"
# CosyVoice 独立服务 GPU 配置
COSYVOICE_GPU="${COSYVOICE_GPU:-auto}"
# PilotTTS 独立服务 GPU 配置
PILOTTS_GPU="${PILOTTS_GPU:-auto}"
# GPT-SoVITS 独立服务 GPU 配置
GPTSOVITS_GPU="${GPTSOVITS_GPU:-auto}"
# Fish-Speech 独立服务 GPU 配置
FISHSPEECH_GPU="${FISHSPEECH_GPU:-auto}"

# 任务队列并发配置
# 基于实际测试，双模型并行时速度下降50-100%，因此默认采用单模型串行
# 如需启用多模型并行，可调整此值（建议根据GPU数量和显存大小设置）
MAX_CONCURRENT_MODELS="${MAX_CONCURRENT_MODELS:-2}"

# 日志分层说明：
#   logs/main/      主进程（app.log=业务日志+uvicorn，audit.log=审计）
#   logs/services/  各子服务（xxx.log=Python logger 轮转日志，xxx.log.stdout=shell 重定向仅收早期崩溃输出）
# 子服务进程内用 RotatingFileHandler 写 xxx.log（轮转安全）；启动脚本只把 stdout/stderr
# 重定向到 xxx.log.stdout（收 import/早期崩溃等未走 logger 的输出），二者不再写同一文件，
# 避免轮转后 fd 指向被改名文件导致日志错乱。

# OmniVoice 独立服务配置
OMNIVOICE_HOST="127.0.0.1"
OMNIVOICE_PORT="${OMNIVOICE_PORT:-8300}"
OMNIVOICE_PID_FILE="$SCRIPT_DIR/run/omnivoice.pid"
OMNIVOICE_LOG_FILE="$SCRIPT_DIR/logs/services/omnivoice.log"
OMNIVOICE_STDOUT_FILE="$SCRIPT_DIR/logs/services/omnivoice.log.stdout"
OMNIVOICE_SCRIPT="$SCRIPT_DIR/services/omnivoice_service.py"

# CosyVoice 独立服务配置
COSYVOICE_HOST="127.0.0.1"
COSYVOICE_PORT="${COSYVOICE_PORT:-8301}"
COSYVOICE_PID_FILE="$SCRIPT_DIR/run/cosyvoice.pid"
COSYVOICE_LOG_FILE="$SCRIPT_DIR/logs/services/cosyvoice.log"
COSYVOICE_STDOUT_FILE="$SCRIPT_DIR/logs/services/cosyvoice.log.stdout"
COSYVOICE_SCRIPT="$SCRIPT_DIR/services/cosyvoice_service.py"

# PilotTTS 独立服务配置
PILOTTS_HOST="127.0.0.1"
PILOTTS_PORT="${PILOTTS_PORT:-8302}"
PILOTTS_PID_FILE="$SCRIPT_DIR/run/pilottts.pid"
PILOTTS_LOG_FILE="$SCRIPT_DIR/logs/services/pilottts.log"
PILOTTS_STDOUT_FILE="$SCRIPT_DIR/logs/services/pilottts.log.stdout"
PILOTTS_SCRIPT="$SCRIPT_DIR/services/pilottts_service.py"

# GPT-SoVITS 独立服务配置
GPTSOVITS_HOST="127.0.0.1"
GPTSOVITS_PORT="${GPTSOVITS_PORT:-8303}"
GPTSOVITS_PID_FILE="$SCRIPT_DIR/run/gptsovits.pid"
GPTSOVITS_LOG_FILE="$SCRIPT_DIR/logs/services/gptsovits.log"
GPTSOVITS_STDOUT_FILE="$SCRIPT_DIR/logs/services/gptsovits.log.stdout"
GPTSOVITS_SCRIPT="$SCRIPT_DIR/services/gptsovits_service.py"

# Fish-Speech 独立服务配置
FISHSPEECH_HOST="127.0.0.1"
FISHSPEECH_PORT="${FISHSPEECH_PORT:-8304}"
FISHSPEECH_PID_FILE="$SCRIPT_DIR/run/fishspeech.pid"
FISHSPEECH_LOG_FILE="$SCRIPT_DIR/logs/services/fishspeech.log"
FISHSPEECH_STDOUT_FILE="$SCRIPT_DIR/logs/services/fishspeech.log.stdout"
FISHSPEECH_SCRIPT="$SCRIPT_DIR/services/fishspeech_service.py"

# FireRedTTS3 独立服务配置（需要 transformers 5.x，与 OmniVoice 同构）
# 24 语种 + 21 中文方言零样本克隆，及音种设计/语义编辑/声学编辑
# 懒加载 + 按需切换 Base/Instruct（单卡 ~10GB）
FIREREDTTS3_GPU="${FIREREDTTS3_GPU:-auto}"
FIREREDTTS3_HOST="127.0.0.1"
FIREREDTTS3_PORT="${FIREREDTTS3_PORT:-8305}"
FIREREDTTS3_PID_FILE="$SCRIPT_DIR/run/fireredtts3.pid"
FIREREDTTS3_LOG_FILE="$SCRIPT_DIR/logs/services/fireredtts3.log"
FIREREDTTS3_STDOUT_FILE="$SCRIPT_DIR/logs/services/fireredtts3.log.stdout"
FIREREDTTS3_SCRIPT="$SCRIPT_DIR/services/fireredtts3_service.py"

# Seed-VC 独立服务配置（音声转换：源音频内容 + 目标音色 → 转换音频）
# 懒加载单模型 ~3GB 显存，与 cosyvoice 共享 slot0 卡
SEEDVC_GPU="${SEEDVC_GPU:-auto}"
SEEDVC_HOST="127.0.0.1"
SEEDVC_PORT="${SEEDVC_PORT:-8306}"
SEEDVC_PID_FILE="$SCRIPT_DIR/run/seedvc.pid"
SEEDVC_LOG_FILE="$SCRIPT_DIR/logs/services/seedvc.log"
SEEDVC_STDOUT_FILE="$SCRIPT_DIR/logs/services/seedvc.log.stdout"
SEEDVC_SCRIPT="$SCRIPT_DIR/services/seedvc_service.py"

# MeanVC 独立服务配置（音声转换：MeanFlow 流式，16kHz 输出）
# 懒加载全链路 ~2GB 显存（WavLM-Large 占大头），与 seedvc 同卡
MEANVC_GPU="${MEANVC_GPU:-auto}"
MEANVC_HOST="127.0.0.1"
MEANVC_PORT="${MEANVC_PORT:-8307}"
MEANVC_PID_FILE="$SCRIPT_DIR/run/meanvc.pid"
MEANVC_LOG_FILE="$SCRIPT_DIR/logs/services/meanvc.log"
MEANVC_STDOUT_FILE="$SCRIPT_DIR/logs/services/meanvc.log.stdout"
MEANVC_SCRIPT="$SCRIPT_DIR/services/meanvc_service.py"

# Vevo 独立服务配置（音声转换：Amphion Vevo-Timbre，24kHz 输出）
# 懒加载全链路 ~3.7GB 显存（FMT 1.35G + Vocos 1.27G + HuBERT-Large 1.26G），与 seedvc/meanvc 同卡
VEVO_GPU="${VEVO_GPU:-auto}"
VEVO_HOST="127.0.0.1"
VEVO_PORT="${VEVO_PORT:-8308}"
VEVO_PID_FILE="$SCRIPT_DIR/run/vevo.pid"
VEVO_LOG_FILE="$SCRIPT_DIR/logs/services/vevo.log"
VEVO_STDOUT_FILE="$SCRIPT_DIR/logs/services/vevo.log.stdout"
VEVO_SCRIPT="$SCRIPT_DIR/services/vevo_service.py"

# so-vits-svc 独立服务（歌声转换 + 训练）
SOVITS_GPU="${SOVITS_GPU:-auto}"
SOVITS_HOST="127.0.0.1"
SOVITS_PORT="${SOVITS_PORT:-8309}"
SOVITS_PID_FILE="$SCRIPT_DIR/run/sovits.pid"
SOVITS_LOG_FILE="$SCRIPT_DIR/logs/services/sovits.log"
SOVITS_STDOUT_FILE="$SCRIPT_DIR/logs/services/sovits.log.stdout"
SOVITS_SCRIPT="$SCRIPT_DIR/services/sovits_service.py"

# AuK 独立服务（腾讯混元语音生成+编辑基础模型，24kHz）
# 统一指令接口 18 种任务模式（生成/内容编辑/声学编辑/副语言编辑/增强分离）
# cpu_offload 硬编码：推理峰值 ~17GB，空闲常驻仅 ~0.6GB；与 seedvc/meanvc/vevo/sovits 同卡
AUK_GPU="${AUK_GPU:-auto}"
AUK_HOST="127.0.0.1"
AUK_PORT="${AUK_PORT:-8310}"
AUK_PID_FILE="$SCRIPT_DIR/run/auk.pid"
AUK_LOG_FILE="$SCRIPT_DIR/logs/services/auk.log"
AUK_STDOUT_FILE="$SCRIPT_DIR/logs/services/auk.log.stdout"
AUK_SCRIPT="$SCRIPT_DIR/services/auk_service.py"

# YuE2 独立服务（m-a-p 歌词→完整歌曲生成，48kHz 立体声）
# bf16 常驻 ~7GB、推理峰值 ~8GB，独立 venv（envs/YuE/.venv，Python 3.12 + torch 2.10）
# 本机为多项目共享 GPU：自动选卡曾撞上外部服务（GPU4 有 15GB 常驻 uvicorn）导致 OOM，
# 故默认钉死 GPU 6（全机唯一整卡空闲）。仍可用 YUE_GPU 环境变量覆盖。
YUE_GPU="${YUE_GPU:-6}"
YUE_HOST="127.0.0.1"
YUE_PORT="${YUE_PORT:-8311}"
YUE_PID_FILE="$SCRIPT_DIR/run/yue.pid"
YUE_LOG_FILE="$SCRIPT_DIR/logs/services/yue.log"
YUE_STDOUT_FILE="$SCRIPT_DIR/logs/services/yue.log.stdout"
YUE_SCRIPT="$SCRIPT_DIR/services/yue_service.py"
YUE_VENV="${YUE_VENV:-$SCRIPT_DIR/envs/YuE/.venv}"

# Dasheng-AudioGen 音频生成微服务（小米；文本→语音/音乐/音效/环境声统一生成）。
# 与 YuE2 同卡 GPU 6 共存（YuE 常驻 ~7GB，Dasheng 懒加载 ~9GB，
# 两者串行使用且各自空闲自动卸载，24GB 卡不会同时满载）。
DASHENG_GPU="${DASHENG_GPU:-6}"
DASHENG_HOST="127.0.0.1"
DASHENG_PORT="${DASHENG_PORT:-8312}"
DASHENG_PID_FILE="$SCRIPT_DIR/run/dasheng.pid"
DASHENG_LOG_FILE="$SCRIPT_DIR/logs/services/dasheng.log"
DASHENG_STDOUT_FILE="$SCRIPT_DIR/logs/services/dasheng.log.stdout"
DASHENG_SCRIPT="$SCRIPT_DIR/services/dasheng_service.py"

# Breeze TTS 2 独立服务（BreezeBlue；四模式 TTS：纯文本/音色设计/克隆/克隆+指令）。
# eager 推理峰值 ~7.4GB，懒加载时由 gpu_picker 动态选卡。
BREEZE_GPU="${BREEZE_GPU:-auto}"
BREEZE_HOST="127.0.0.1"
BREEZE_PORT="${BREEZE_PORT:-8317}"
BREEZE_PID_FILE="$SCRIPT_DIR/run/breeze.pid"
BREEZE_LOG_FILE="$SCRIPT_DIR/logs/services/breeze.log"
BREEZE_STDOUT_FILE="$SCRIPT_DIR/logs/services/breeze.log.stdout"
BREEZE_SCRIPT="$SCRIPT_DIR/services/breeze_service.py"

# Faster CosyVoice 独立服务（yuekai/faster-cosyvoice；vLLM+投机解码加速 CosyVoice3 零样本克隆）。
# 独立仓库独立 uv venv（envs/faster-cosyvoice，Python 3.12 + vLLM cu130 fork）。
# 懒加载：supervisor（8319，主 .venv）常驻，fcv 本体（8318）首请求拉起
# （冷启动 ~150s，vLLM + token2wav 全量加载），空闲 900s 自动卸载释放整卡。
# 加载前 gpu_picker 动态选卡（默认候选含全部卡），不再钉死 7 号卡。
FCV_DIR="${FCV_DIR:-$SCRIPT_DIR/envs/faster-cosyvoice}"
FCV_GPU="${FCV_GPU:-auto}"
FCV_HOST="127.0.0.1"
FCV_PORT="${FCV_PORT:-8318}"
FCV_PID_FILE="$SCRIPT_DIR/run/fcv.pid"
FCV_LOG_FILE="$SCRIPT_DIR/logs/services/fcv.log"
FCV_STDOUT_FILE="$SCRIPT_DIR/logs/services/fcv.log.stdout"
# fcv 注册/心跳侧车（主 .venv）：向主服务注册表上报 fcv 状态，设备管理页才可见
FCV_SIDECAR_PORT="${FCV_SIDECAR_PORT:-8319}"
FCV_SIDECAR_PID_FILE="$SCRIPT_DIR/run/fcv_sidecar.pid"
FCV_SIDECAR_SCRIPT="$SCRIPT_DIR/services/fcosyvoice_service.py"

# Drama 3 独立服务（Fish Audio Drama 3 int4，35B MoE TTS；经 SGLang-Omni 服务化）。
# 独立仓库独立 venv（envs/sglang-omni/，Python 3.11 + torch 2.14 + sglang[fishaudio]）。
# 懒加载：supervisor（8320，主 .venv）常驻，sgl-omni 本体（8321）首请求拉起，
# 两卡分置（engine 独占一张 ~21GB + preprocessing/vocoder 共置一张 ~9GB），
# 冷启动 ~3-8 分钟（int4 权重 22GB + warmup），空闲 900s 自动卸载释放两张整卡。
# 加载前 gpu_picker 动态选两张卡（默认候选含全部卡）。
DRAMA3_MODEL_SNAPSHOT="${DRAMA3_MODEL_SNAPSHOT:-$SCRIPT_DIR/models/hf_cache/hub/models--fishaudio--drama-3-int4/snapshots/a6f588691a13b6607cb09f9800556487ab7aa0fe}"
DRAMA3_GPU="${DRAMA3_GPU:-auto}"
DRAMA3_HOST="127.0.0.1"
DRAMA3_BODY_PORT="${DRAMA3_BODY_PORT:-8321}"
DRAMA3_SIDECAR_PORT="${DRAMA3_SIDECAR_PORT:-8320}"
DRAMA3_SIDECAR_PID_FILE="$SCRIPT_DIR/run/drama3_sidecar.pid"
DRAMA3_STDOUT_FILE="$SCRIPT_DIR/logs/services/drama3.log.stdout"
DRAMA3_SIDECAR_SCRIPT="$SCRIPT_DIR/services/drama3_service.py"
SGL_OMNI_DIR="${SGL_OMNI_DIR:-$SCRIPT_DIR/envs/sglang-omni}"

# Higgs TTS 3 懒加载监管服务（Boson AI，4B Qwen3 backbone，102 语言，
# 行内控制 token：21 情绪/3 风格/9 音效/韵律；研究与非商用许可）。
# 与 drama3 共用 envs/sglang-omni 独立 venv（sgl-omni serve）。
# 懒加载：supervisor（8324，主 .venv）常驻，sgl-omni 本体（8325）首请求拉起，
# 单卡（~21GB：engine 0.85 + vocoder 0.1 + audio_encoder 0.03 份额），
# 首次冷启动 ~13 分钟（triton autotune + 150 帧 decode CUDA graph capture，
# 缓存就位后 ~2 分钟），空闲 900s 自动卸载释放整卡。
# 加载前 gpu_picker 动态选一张卡（门槛 21000MB）。
HIGGS_MODEL_PATH="${HIGGS_MODEL_PATH:-$SCRIPT_DIR/models/Higgs-TTS-3/higgs-tts-3-4b-sgl}"
HIGGS_GPU="${HIGGS_GPU:-auto}"
HIGGS_HOST="127.0.0.1"
HIGGS_BODY_PORT="${HIGGS_BODY_PORT:-8325}"
HIGGS_SIDECAR_PORT="${HIGGS_SIDECAR_PORT:-8324}"
HIGGS_SIDECAR_PID_FILE="$SCRIPT_DIR/run/higgs_sidecar.pid"
HIGGS_STDOUT_FILE="$SCRIPT_DIR/logs/services/higgs.log.stdout"
HIGGS_SIDECAR_SCRIPT="$SCRIPT_DIR/services/higgs_tts3_service.py"
HIGGS_LOAD_TIMEOUT="${HIGGS_LOAD_TIMEOUT:-1800}"

# ACE-Music V1 Flash 懒加载监管服务（TimeDomain，2026-12；looped Qwen3.5-2B +
# DiT + 音频解码器，歌词→48kHz 立体声整曲；WildSongBench 开源榜第一 6.582）。
# 原生服务为 Rust 二进制（envs/acemusic/bin/acemusic）+ 独立 uv venv
# （envs/acemusic/src/.venv），supervisor 接管生命周期：懒加载选卡（门槛 18000MB）
# → 注入缓存重定向环境变量拉起 serve（8327）→ 空闲 900s 杀进程树释放整卡。
ACEMUSIC_GPU="${ACEMUSIC_GPU:-auto}"
# 动态选卡候选列表：为空时 gpu_picker 回退 GPU_ID=auto→[0]，常驻满卡时无处可去（2026-12-16 实测）
ACEMUSIC_GPU_CANDIDATES="${ACEMUSIC_GPU_CANDIDATES:-0,1,2,3,4,5,6,7}"
ACEMUSIC_HOST="127.0.0.1"
ACEMUSIC_BODY_PORT="${ACEMUSIC_BODY_PORT:-8327}"
ACEMUSIC_SIDECAR_PORT="${ACEMUSIC_SIDECAR_PORT:-8326}"
ACEMUSIC_SIDECAR_PID_FILE="$SCRIPT_DIR/run/acemusic_sidecar.pid"
ACEMUSIC_STDOUT_FILE="$SCRIPT_DIR/logs/services/acemusic.log.stdout"
ACEMUSIC_SIDECAR_SCRIPT="$SCRIPT_DIR/services/acemusic_service.py"
ACEMUSIC_BIN="${ACEMUSIC_BIN:-$SCRIPT_DIR/envs/acemusic/bin/acemusic}"
ACEMUSIC_MODELS="${ACEMUSIC_MODELS:-$SCRIPT_DIR/models/ACE-Music}"
ACEMUSIC_PYTHON="${ACEMUSIC_PYTHON:-$SCRIPT_DIR/envs/acemusic/src/.venv/bin/python}"


# Ming-3.0-tts 独立服务（蚂蚁 inclusionAI，MIT；0.5B 七模式 TTS，44.1kHz）。
# 独立仓库独立 venv（envs/Ming-3.0-tts，Python 3.11 + torch 2.6.0 + pynini）。
# 懒加载：supervisor（8323，主 .venv 不行——本服务自带独立 venv）常驻，
# worker 首请求拉起，空闲 900s 自动杀 worker 释放整卡。
MINGTTS_GPU="${MINGTTS_GPU:-auto}"
MINGTTS_HOST="127.0.0.1"
MINGTTS_PORT="${MINGTTS_PORT:-8323}"
MINGTTS_PID_FILE="$SCRIPT_DIR/run/mingtts.pid"
MINGTTS_LOG_FILE="$SCRIPT_DIR/logs/services/mingtts.log"
MINGTTS_STDOUT_FILE="$SCRIPT_DIR/logs/services/mingtts.log.stdout"
MINGTTS_SCRIPT="$SCRIPT_DIR/services/mingtts_service.py"
MINGTTS_VENV="${MINGTTS_VENV:-$SCRIPT_DIR/envs/Ming-3.0-tts/.venv}"

# ========== 原主进程本地引擎拆出的独立微服务（2026-09）==========
# VoxCPM 独立服务（30 语种无 Tokenizer TTS；懒加载 ~5.8GB）
VOXCPM_GPU="${VOXCPM_GPU:-auto}"
VOXCPM_HOST="127.0.0.1"
VOXCPM_PORT="${VOXCPM_PORT:-8313}"
VOXCPM_PID_FILE="$SCRIPT_DIR/run/voxcpm.pid"
VOXCPM_LOG_FILE="$SCRIPT_DIR/logs/services/voxcpm.log"
VOXCPM_STDOUT_FILE="$SCRIPT_DIR/logs/services/voxcpm.log.stdout"
VOXCPM_SCRIPT="$SCRIPT_DIR/services/voxcpm_service.py"

# dots.tts 独立服务（连续自回归+流匹配 TTS；懒加载 ~8GB）
DOTSTTS_GPU="${DOTSTTS_GPU:-auto}"
DOTSTTS_HOST="127.0.0.1"
DOTSTTS_PORT="${DOTSTTS_PORT:-8314}"
DOTSTTS_PID_FILE="$SCRIPT_DIR/run/dotstts.pid"
DOTSTTS_LOG_FILE="$SCRIPT_DIR/logs/services/dotstts.log"
DOTSTTS_STDOUT_FILE="$SCRIPT_DIR/logs/services/dotstts.log.stdout"
DOTSTTS_SCRIPT="$SCRIPT_DIR/services/dotstts_service.py"

# Qwen3-TTS 独立服务（1.7B 三类型 Base/CustomVoice/VoiceDesign；懒加载 ~3.5GB）
QWEN3TTS_GPU="${QWEN3TTS_GPU:-auto}"
QWEN3TTS_HOST="127.0.0.1"
QWEN3TTS_PORT="${QWEN3TTS_PORT:-8315}"
QWEN3TTS_PID_FILE="$SCRIPT_DIR/run/qwen3tts.pid"
QWEN3TTS_LOG_FILE="$SCRIPT_DIR/logs/services/qwen3tts.log"
QWEN3TTS_STDOUT_FILE="$SCRIPT_DIR/logs/services/qwen3tts.log.stdout"
QWEN3TTS_SCRIPT="$SCRIPT_DIR/services/qwen3tts_service.py"

# IndexTTS 独立服务（IndexTTS2 克隆；懒加载 ~3GB）
INDEXTTS_GPU="${INDEXTTS_GPU:-auto}"
INDEXTTS_HOST="127.0.0.1"
INDEXTTS_PORT="${INDEXTTS_PORT:-8316}"
INDEXTTS_PID_FILE="$SCRIPT_DIR/run/indextts.pid"
INDEXTTS_LOG_FILE="$SCRIPT_DIR/logs/services/indextts.log"
INDEXTTS_STDOUT_FILE="$SCRIPT_DIR/logs/services/indextts.log.stdout"
INDEXTTS_SCRIPT="$SCRIPT_DIR/services/indextts_service.py"

# HTTPS 配置（留空则使用 HTTP）
# 生成自签名证书: openssl req -x509 -newkey rsa:2048 -keyout ssl/key.pem -out ssl/cert.pem -days 365 -nodes
SSL_CERT="ssl/cert.pem"  # SSL 证书路径，如 "ssl/cert.pem"
SSL_KEY="ssl/key.pem"   # SSL 私钥路径，如 "ssl/key.pem"

# 路径配置
MODELS_DIR="models"
OUTPUTS_DIR="outputs"
LOGS_DIR="logs"
SPEAKERS_DIR="speakers"

# 日志配置
LOG_LEVEL="INFO"
LOG_MAX_SIZE="50"
LOG_BACKUP_COUNT="5"

# 离线模式（1=启用，0=禁用）
TRANSFORMERS_OFFLINE="1"
HF_HUB_OFFLINE="1"
SKIP_CHECK=false
RELOAD=false
OFFLINE_MODE=false

# ========== 模型预加载配置 ==========
# 所有独立服务默认不预加载，首次调用时按需加载
# 空闲超时后自动卸载模型释放显存
PRELOAD_OMNIVOICE="${PRELOAD_OMNIVOICE:-0}"   # 1=启动时加载, 0=按需加载
PRELOAD_COSYVOICE="${PRELOAD_COSYVOICE:-0}"   # 1=启动时加载, 0=按需加载
PRELOAD_PILOTTS="${PRELOAD_PILOTTS:-0}"       # 1=启动时加载, 0=按需加载
PRELOAD_GPTSOVITS="${PRELOAD_GPTSOVITS:-0}"   # 1=启动时加载, 0=按需加载
PRELOAD_FISHSPEECH="${PRELOAD_FISHSPEECH:-0}"   # 1=启动时加载, 0=按需加载
# Fish-Speech KV 缓存长度：32K 缓存≈9GB 时模型峰值 ~24GB 必须独占空卡；
# 16K 峰值 ~21GB 仍难与邻居共卡；8K 缓存≈2.3GB、峰值 ~19GB，可容纳
# 单个 ~3.6GB 的邻居（常规 TTS 文本 <1000 token，8K 绰绰有余）。
# 评审 2567602：与 services/catalog.yaml 第 69 行默认值统一为 32768（口径不一致
# 影响 KV 缓存与 needed_mb 计算）
export FISHSPEECH_MAX_SEQ_LEN="${FISHSPEECH_MAX_SEQ_LEN:-32768}"
PRELOAD_FIREREDTTS3="${PRELOAD_FIREREDTTS3:-0}"  # 1=启动时加载, 0=按需加载
PRELOAD_VOXCPM="${PRELOAD_VOXCPM:-0}"          # 1=启动时加载, 0=按需加载
PRELOAD_DOTSTTS="${PRELOAD_DOTSTTS:-0}"        # 1=启动时加载, 0=按需加载
PRELOAD_QWEN3TTS="${PRELOAD_QWEN3TTS:-0}"      # 1=启动时加载, 0=按需加载
PRELOAD_INDEXTTS="${PRELOAD_INDEXTTS:-0}"      # 1=启动时加载, 0=按需加载
PRELOAD_SEEDVC="${PRELOAD_SEEDVC:-0}"          # 1=启动时加载, 0=按需加载
PRELOAD_MEANVC="${PRELOAD_MEANVC:-0}"          # 1=启动时加载, 0=按需加载
PRELOAD_VEVO="${PRELOAD_VEVO:-0}"              # 1=启动时加载, 0=按需加载
PRELOAD_SOVITS="${PRELOAD_SOVITS:-0}"          # 1=启动时加载, 0=按需加载
PRELOAD_AUK="${PRELOAD_AUK:-0}"                # 1=启动时加载, 0=按需加载（权重已下架，仅保留开关）
PRELOAD_YUE="${PRELOAD_YUE:-0}"                # 1=启动时加载, 0=按需加载
PRELOAD_DASHENG="${PRELOAD_DASHENG:-0}"        # 1=启动时加载, 0=按需加载
PRELOAD_BREEZE="${PRELOAD_BREEZE:-0}"          # 1=启动时加载, 0=按需加载
PRELOAD_MINGTTS="${PRELOAD_MINGTTS:-0}"        # 1=启动时加载, 0=按需加载（权重已下架，仅保留开关）

# ========== 启动等待超时配置（秒）==========
# 子服务首次启动需加载大量依赖（torch/transformers 等），导入阶段即可达 20-30s，
# 故默认值留足余量。可通过环境变量覆盖，例如 START_WAIT_NO_PRELOAD=90 ./start_server.sh start
START_WAIT_NO_PRELOAD="${START_WAIT_NO_PRELOAD:-60}"   # 不预加载时的等待秒数（默认 60）
START_WAIT_PRELOAD="${START_WAIT_PRELOAD:-180}"        # 预加载时的等待秒数（默认 180）

# ========== 空闲超时与心跳配置 ==========
IDLE_TIMEOUT="${IDLE_TIMEOUT:-900}"           # 空闲超时秒数，默认 15 分钟
HEARTBEAT_INTERVAL="${HEARTBEAT_INTERVAL:-60}" # 心跳间隔秒数，默认 1 分钟

# 颜色定义
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

# 打印带颜色的消息
print_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

print_success() {
    echo -e "${GREEN}[✓]${NC} $1"
}

print_error() {
    echo -e "${RED}[✗]${NC} $1"
}

print_warn() {
    echo -e "${YELLOW}[!]${NC} $1"
}

print_step() {
    echo -e "${CYAN}[→]${NC} $1"
}

# 轮转 stdout 日志：启动前把旧的 xxx.log.stdout 改名为 xxx.log.stdout.1（只保留一代）。
# .stdout 是 shell 重定向文件，没有 Python logger 的 RotatingFileHandler，
# 不轮转会无限增长（曾涨到 40MB+）。每个启动点在重定向前调用本函数。
rotate_stdout_log() {
    local file="$1"
    if [ -s "$file" ]; then
        mv -f "$file" "${file}.1" 2>/dev/null
    else
        : > "$file" 2>/dev/null || true
    fi
}

# ========== 动态 GPU 选择 ==========
# 启动时探测各卡空闲显存，为服务选当前最空的卡。
# 共享环境下其他用户/项目的占用是动态的，写死 GPU 编号不健壮：
# 启动时目标卡可能已被占满导致 OOM 或启动失败。
#
# 策略：每个服务的 *_GPU 默认值设为 "auto"，启动时调用 pick_gpu 动态选择。
# 用户仍可显式 export MAIN_GPU=2 钉死某卡（设为具体数字则跳过自动选择）。
#
# 参数: $1=服务名(用于日志)  $2=最小空闲显存MB(可选,默认4000)
# 输出: 选中的 GPU 编号（echo 到 stdout）
# 副作用: 记入 _USED_GPUS，避免本次启动多个服务选同一张卡
_USED_GPUS=()

# 选出当前空闲显存最多的 N 张卡，按空闲降序输出（逗号分隔）。
# 用于主进程多卡化：主进程可见这 N 张卡，slot0=最空闲卡，slot N-1=第N空闲卡。
# 参数: $1=需要的卡数(默认4)  $2=每卡最小空闲MB(可选,默认8000)
# 输出: 逗号分隔的 GPU 编号列表（echo 到 stdout）
pick_top_gpus() {
    local count="${1:-4}"
    local min_free_mb="${2:-8000}"

    local gpu_list
    gpu_list=$(nvidia-smi --query-gpu=index,memory.free --format=csv,noheader,nounits 2>/dev/null) || {
        print_warn "[pick_top_gpus] nvidia-smi 查询失败，回退到 GPU 0,1,2,3" >&2
        echo "0,1,2,3"; return
    }

    # 按空闲显存降序排序，取前 count 张满足阈值的卡
    local sorted
    sorted=$(echo "$gpu_list" | tr -d ' ' | sort -t',' -k2 -nr)
    local result=()
    local fallback=()
    while IFS=',' read -r idx free; do
        [ -z "$idx" ] && continue
        # 校验显存值为纯数字，非数字（如 [N/A]）跳过避免 "integer expression expected"
        if ! [[ "$free" =~ ^[0-9]+$ ]]; then
            print_warn "[pick_top_gpus] 卡 $idx 显存值异常(非数字: $free)，跳过该卡" >&2
            continue
        fi
        if [ "${free:-0}" -ge "$min_free_mb" ]; then
            result+=("$idx")
            [ "${#result[@]}" -ge "$count" ] && break
        fi
        fallback+=("$idx")
    done <<< "$sorted"

    # 不够阈值则用 fallback 补足
    if [ "${#result[@]}" -lt "$count" ]; then
        print_warn "[pick_top_gpus] 仅 ${#result[@]} 张卡满足 ${min_free_mb}MB，用最空卡补足" >&2
        for g in "${fallback[@]}"; do
            # 跳过已选的
            local skip=0
            for r in "${result[@]}"; do [ "$r" = "$g" ] && skip=1 && break; done
            [ "$skip" = "1" ] && continue
            result+=("$g")
            [ "${#result[@]}" -ge "$count" ] && break
        done
    fi

    # 输出逗号分隔
    local out=""
    for g in "${result[@]}"; do out="${out:+$out,}$g"; done
    echo "$out"
}

pick_gpu() {
    local service_name="$1"
    local min_free_mb="${2:-4000}"

    # 查询各卡空闲显存（MB），输出 "index free_mb"，按空闲降序
    local gpu_list
    gpu_list=$(nvidia-smi --query-gpu=index,memory.free --format=csv,noheader,nounits 2>/dev/null) || {
        print_warn "[$service_name] nvidia-smi 查询失败，回退到 GPU 0" >&2
        echo "0"; return
    }

    # 构建候选列表：跳过本次启动已分配的卡（读 _USED_GPUS，仅读不写）
    local best_gpu=""
    local best_free=-1
    local fallback_gpu=""
    local fallback_free=-1
    while IFS=',' read -r idx free; do
        idx=$(echo "$idx" | tr -d ' ')
        free=$(echo "$free" | tr -d ' ')
        # 跳过已分配的卡
        local used=0
        for g in "${_USED_GPUS[@]}"; do
            if [ "$g" = "$idx" ]; then used=1; break; fi
        done
        [ "$used" = "1" ] && continue
        # 校验显存值为纯数字，非数字（如 [N/A]）跳过该卡避免 "integer expression expected"
        if ! [[ "$free" =~ ^[0-9]+$ ]]; then
            print_warn "[$service_name] 卡 $idx 显存值异常(非数字: $free)，跳过该卡" >&2
            continue
        fi
        # 记录最空闲的候选（无论是否够 min_free，作 fallback）
        if [ "$free" -gt "$fallback_free" ]; then
            fallback_gpu="$idx"; fallback_free="$free"
        fi
        # 满足最小显存要求的最空卡
        if [ "$free" -ge "$min_free_mb" ] && [ "$free" -gt "$best_free" ]; then
            best_gpu="$idx"; best_free="$free"
        fi
    done <<< "$gpu_list"

    # 选卡并日志（不在此写 _USED_GPUS，由调用方 resolve_gpu 在主 shell 写入，
    # 避免 $(pick_gpu) 命令替换在子 shell 中丢失副作用）
    # 注意：诊断日志必须重定向到 stderr(>&2)，否则被 $(pick_gpu) 捕获进 stdout，
    # 污染返回值（GPU_ID 会带上 "[INFO] 动态选择 GPU 0..." 文本）。
    local chosen
    if [ -n "$best_gpu" ]; then
        chosen="$best_gpu"
        print_info "[$service_name] 动态选择 GPU $chosen（空闲 ${best_free}MB ≥ ${min_free_mb}MB）" >&2
    elif [ -n "$fallback_gpu" ]; then
        # 没有满足阈值的卡，用最空的兜底并警告
        chosen="$fallback_gpu"
        print_warn "[$service_name] 无 GPU 满足 ${min_free_mb}MB 空闲阈值，回退到最空的 GPU $chosen（仅空闲 ${fallback_free}MB），可能 OOM" >&2
    else
        print_warn "[$service_name] 无可用 GPU，回退到 GPU 0" >&2
        chosen="0"
    fi

    echo "$chosen"
}

# 生成子服务的运行期选卡候选列表（GPU_CANDIDATES）。
# 背景：本机为多项目共享 GPU，外部进程（vLLM 等）会动态占用/释放显存。
# 启动时钉死的单卡在服务运行数周后可能已被占满，懒加载一触发就 OOM，
# 且 OOM 驱逐机制只作用于本系统注册的服务，够不着外部进程。
# 方案：CUDA_VISIBLE_DEVICES 不再钉单卡，而是传全部物理卡（或用户指定的
# 候选集），子服务在每次懒加载时经 backend/core/gpu_picker.py 探测各卡
# 空闲显存、选一张装得下的卡（torch.cuda.set_device 切默认设备）。
# 参数: $1=变量名(如 COSYVOICE_GPU)，读其当前值：
#   - 单卡号（含 auto 解析结果）：候选=全部物理卡（服务加载时自动避开占满的卡）
#   - 逗号分隔多卡：候选=该列表（用户显式限定候选集）
# 通过 nameref 设置 <名>_CANDIDATES 变量。
build_gpu_candidates() {
    local -n _gpu_val="$1"
    local -n _cand_ref="${1}_CANDIDATES"
    local all_gpus
    all_gpus=$(nvidia-smi --query-gpu=index --format=csv,noheader 2>/dev/null | tr -d ' ' | paste -sd, -)
    if [[ "$_gpu_val" == *","* ]]; then
        # 用户显式指定多卡候选集，尊重之
        _cand_ref="$_gpu_val"
    elif [ -n "$all_gpus" ]; then
        _cand_ref="$all_gpus"
    else
        # nvidia-smi 不可用时退回单卡（行为等同旧版）
        _cand_ref="$_gpu_val"
        print_warn "[${1}] nvidia-smi 查询失败，GPU 候选列表退回单卡 $_gpu_val" >&2
    fi
}

# 解析 *_GPU 配置：auto → 动态选择，其他 → 原样使用
# 参数: $1=变量名(如 MAIN_GPU)  $2=服务名  $3=最小空闲MB(可选)
# 通过 nameref 修改变量值。_USED_GPUS 的更新在此处（主 shell）执行，
# 不在 pick_gpu 内（避免命令替换子 shell 丢失数组写入）。
resolve_gpu() {
    local -n _gpu_ref="$1"
    local service_name="$2"
    local min_free_mb="${3:-4000}"
    if [ "$_gpu_ref" = "auto" ]; then
        _gpu_ref=$(pick_gpu "$service_name" "$min_free_mb")
        _USED_GPUS+=("$_gpu_ref")
    else
        print_info "[$service_name] 使用指定 GPU $_gpu_ref（用户显式配置，跳过自动选择）"
        _USED_GPUS+=("$_gpu_ref")
    fi
}

# 统一解析所有服务的 GPU 配置（多卡版）。
# 主进程可见 4 张卡（pick_top_gpus 选最空闲的 4 张），4 个本地引擎分散到这 4 卡。
# 4 个轻量子服务按槽位分配到对应物理卡，与本地引擎共享卡（互不冲突：同卡组并发=1 串行）。
# Fish-Speech 因单模型 ~21GB 常驻，独占主进程 4 卡之外的空闲卡，不与本地引擎共享。
# 分配表（slot = 空闲降序的物理卡序号）：
#   slot0: dotstts + cosyvoice
#   slot1: voxcpm  + omnivoice
#   slot2: qwen3tts+ gptsovits + pilottts
#   slot3: indextts （独享，不再与 fishspeech 共享）
#   fishspeech: 独占主进程 4 卡之外的空闲卡（单模型 ~21GB，不能与本地引擎共享）
resolve_all_gpus() {
    _USED_GPUS=()
    print_step "解析 GPU 分配（多卡：主进程选最空闲的 4 张卡）..."

    # 主进程选 4 张卡（逗号分隔，按空闲降序 → slot0..3）
    MAIN_GPUS="${MAIN_GPUS:-auto}"
    if [ "$MAIN_GPUS" = "auto" ]; then
        MAIN_GPUS=$(pick_top_gpus 4 8000)
    fi
    print_info "主进程可见 GPU: $MAIN_GPUS (slot0..3 = 空闲降序)"

    # 拆成 4 个物理卡号，供子服务分配引用
    local IFS=','
    read -r SLOT0_GPU SLOT1_GPU SLOT2_GPU SLOT3_GPU <<< "$MAIN_GPUS"
    unset IFS

    # 校验槽位完整性：可用物理卡不足 4 张时，空串会导致子服务以空
    # CUDA_VISIBLE_DEVICES 启动（禁用 GPU）而静默失败，故显式报错退出
    if [ -z "$SLOT0_GPU" ] || [ -z "$SLOT1_GPU" ] || [ -z "$SLOT2_GPU" ] || [ -z "$SLOT3_GPU" ]; then
        print_error "可用 GPU 不足 4 张（MAIN_GPUS=$MAIN_GPUS），多卡模式需要 ≥4 张物理卡" >&2
        exit 1
    fi

    # 导出 ENGINE_GPU_SLOTS 给主进程（本地引擎→槽位号，与 gpu_allocator 默认值一致）
    export ENGINE_GPU_SLOTS='{"dotstts":0,"voxcpm":1,"qwen3tts":2,"indextts":3,"qwen3tts_1.7B_Base":2,"qwen3tts_1.7B_CustomVoice":2,"qwen3tts_1.7B_VoiceDesign":2}'
    # GPU_ID 取第一张卡（兼容旧代码中读 GPU_ID 的地方，如 model_manager 全局回退）
    export GPU_ID="$SLOT0_GPU"

    # 子服务分配到对应物理卡（auto → 按 slot 分配；用户显式指定则尊重）
    if [ "$COSYVOICE_GPU" = "auto" ]; then COSYVOICE_GPU="$SLOT0_GPU"; fi
    # Seed-VC 音声转换懒加载 ~3GB，与 cosyvoice 共享 slot0（同卡并发由任务队列
    # GPU 组隔离 + seedvc 服务内 _infer_lock 串行保护，不会同时挤卡）
    if [ "$SEEDVC_GPU" = "auto" ]; then SEEDVC_GPU="$SLOT0_GPU"; fi
    # MeanVC 懒加载 ~2GB，与 seedvc/cosyvoice 同 slot0（同理由 GPU 组 + 服务内
    # _infer_lock 串行保护）
    if [ "$MEANVC_GPU" = "auto" ]; then MEANVC_GPU="$SLOT0_GPU"; fi
    # Vevo 懒加载 ~3.7GB，与 seedvc/meanvc 同 slot0（同理由 GPU 组 + 服务内
    # _infer_lock 串行保护）
    if [ "$VEVO_GPU" = "auto" ]; then VEVO_GPU="$SLOT0_GPU"; fi
    if [ "$SOVITS_GPU" = "auto" ]; then SOVITS_GPU="$SLOT0_GPU"; fi
    # AuK cpu_offload 推理峰值 ~17GB 但空闲常驻仅 ~0.6GB，与 seedvc/meanvc/vevo/
    # sovits 同 slot0（同卡并发由 GPU 组隔离 + auk 服务内 _infer_lock 串行保护）
    if [ "$AUK_GPU" = "auto" ]; then AUK_GPU="$SLOT0_GPU"; fi
    if [ "$OMNIVOICE_GPU" = "auto" ]; then OMNIVOICE_GPU="$SLOT1_GPU"; fi
    if [ "$GPTSOVITS_GPU" = "auto" ]; then GPTSOVITS_GPU="$SLOT2_GPU"; fi
    if [ "$PILOTTS_GPU" = "auto" ]; then PILOTTS_GPU="$SLOT2_GPU"; fi
    # 记入 _USED_GPUS（子服务单独重启时避免重复选同一卡用）
    _USED_GPUS+=("$SLOT0_GPU" "$SLOT1_GPU" "$SLOT2_GPU" "$SLOT3_GPU")
    # Fish-Speech 单模型常驻 ~21GB，绝不能与本地引擎共享 slot3（会导致 indextts
    # 等同卡引擎加载 OOM）。auto 时从主进程 4 卡之外的空闲卡中独立挑选一张
    # （≥8000MB），实现独占；用户显式指定 FISHSPEECH_GPU 则尊重。
    if [ "$FISHSPEECH_GPU" = "auto" ]; then
        FISHSPEECH_GPU=$(pick_gpu "Fish-Speech" 8000)
        _USED_GPUS+=("$FISHSPEECH_GPU")
    fi
    # FireRedTTS3 懒加载单模型 ~10GB（Base 或 Instruct 互斥切换），需 ≥12GB 空闲的独立卡。
    # 与 Fish-Speech 一样从主进程 4 卡之外独立挑选，避免与本地引擎同卡 OOM。
    if [ "$FIREREDTTS3_GPU" = "auto" ]; then
        FIREREDTTS3_GPU=$(pick_gpu "FireRedTTS3" 12000)
        _USED_GPUS+=("$FIREREDTTS3_GPU")
    fi
    # YuE2 bf16 常驻 ~7GB、推理峰值 ~8GB，需 ≥10GB 空闲的独立卡，
    # 与 Fish-Speech 一样从主进程 4 卡之外独立挑选，避免与本地引擎同卡 OOM。
    if [ "$YUE_GPU" = "auto" ]; then
        YUE_GPU=$(pick_gpu "YuE2" 10000)
        _USED_GPUS+=("$YUE_GPU")
    fi
    # Dasheng-AudioGen 懒加载常驻 ~9GB；默认与 YuE 同卡 6（两者均空闲自动卸载），
    # 也可用 DASHENG_GPU=auto 独立挑卡
    if [ "$DASHENG_GPU" = "auto" ]; then
        DASHENG_GPU=$(pick_gpu "Dasheng" 12000)
        _USED_GPUS+=("$DASHENG_GPU")
    fi
    # 拆出主进程的 4 个本地引擎：auto 时给一个回退提示值（实际加载由服务内
    # gpu_picker 动态选卡，此处仅为 GPU_ID 环境变量初始值）
    if [ "$VOXCPM_GPU" = "auto" ]; then VOXCPM_GPU="$SLOT1_GPU"; fi
    if [ "$DOTSTTS_GPU" = "auto" ]; then DOTSTTS_GPU="$SLOT0_GPU"; fi
    if [ "$QWEN3TTS_GPU" = "auto" ]; then QWEN3TTS_GPU="$SLOT2_GPU"; fi
    if [ "$INDEXTTS_GPU" = "auto" ]; then INDEXTTS_GPU="$SLOT3_GPU"; fi

    # 为所有子服务生成运行期选卡候选列表（懒加载时动态避开被外部进程占满的卡）
    build_gpu_candidates OMNIVOICE_GPU
    build_gpu_candidates COSYVOICE_GPU
    build_gpu_candidates PILOTTS_GPU
    build_gpu_candidates GPTSOVITS_GPU
    build_gpu_candidates FISHSPEECH_GPU
    build_gpu_candidates FIREREDTTS3_GPU
    build_gpu_candidates SEEDVC_GPU
    build_gpu_candidates MEANVC_GPU
    build_gpu_candidates VEVO_GPU
    build_gpu_candidates SOVITS_GPU
    build_gpu_candidates AUK_GPU
    build_gpu_candidates YUE_GPU
    build_gpu_candidates DASHENG_GPU
    build_gpu_candidates BREEZE_GPU
    build_gpu_candidates VOXCPM_GPU
    build_gpu_candidates DOTSTTS_GPU
    build_gpu_candidates QWEN3TTS_GPU
    build_gpu_candidates INDEXTTS_GPU

    print_info "子服务 GPU: cosyvoice=$COSYVOICE_GPU omnivoice=$OMNIVOICE_GPU gptsovits=$GPTSOVITS_GPU pilottts=$PILOTTS_GPU fishspeech=$FISHSPEECH_GPU fireredtts3=$FIREREDTTS3_GPU seedvc=$SEEDVC_GPU meanvc=$MEANVC_GPU vevo=$VEVO_GPU sovits=$SOVITS_GPU auk=$AUK_GPU yue=$YUE_GPU dasheng=$DASHENG_GPU breeze=$BREEZE_GPU fcv=$FCV_GPU drama3=$DRAMA3_GPU mingtts=$MINGTTS_GPU"
}

# 检查服务是否真正就绪（端口监听 + /health 响应）。
# 与 is_*_running（仅判断进程存活）区分：进程可能活着但还没监听端口（启动中）或已僵死。
# 参数: $1=端口  返回: 0=就绪, 1=未就绪
is_service_ready() {
    local port="$1"
    curl -s -m 2 "http://127.0.0.1:${port}/health" >/dev/null 2>&1
}

# 帮助信息
usage() {
    echo "用法: $0 <命令> [选项]"
    echo ""
    echo "命令:"
    echo "  start      启动服务"
    echo "  stop       停止服务"
    echo "  restart    重启服务"
    echo "  status     查看服务状态"
    echo ""
    echo "主服务命令（不动子服务，改主服务代码/配置后用）:"
    echo "  restart-main    只重启主服务（子服务保持运行，start 会跳过已在运行的）"
    echo "  stop-main       只停止主服务"
    echo ""
    echo "OmniVoice 独立服务命令:"
    echo "  start-omnivoice      启动 OmniVoice 独立服务"
    echo "  stop-omnivoice       停止 OmniVoice 独立服务"
    echo "  restart-omnivoice    重启 OmniVoice 独立服务"
    echo "  status-omnivoice     查看 OmniVoice 服务状态"
    echo ""
    echo "CosyVoice 独立服务命令:"
    echo "  start-cosyvoice      （已下架 retired，不可用）"
    echo "  stop-cosyvoice       （已下架 retired，不可用）"
    echo "  restart-cosyvoice    （已下架 retired，不可用）"
    echo "  status-cosyvoice     （已下架 retired，不可用）"
    echo ""
    echo "PilotTTS 独立服务命令:"
    echo "  start-pilottts       启动 PilotTTS 独立服务"
    echo "  stop-pilottts        停止 PilotTTS 独立服务"
    echo "  restart-pilottts     重启 PilotTTS 独立服务"
    echo "  status-pilottts      查看 PilotTTS 服务状态"
    echo ""
    echo "GPT-SoVITS 独立服务命令:"
    echo "  start-gptsovits     启动 GPT-SoVITS 独立服务"
    echo "  stop-gptsovits      停止 GPT-SoVITS 独立服务"
    echo "  restart-gptsovits   重启 GPT-SoVITS 独立服务"
    echo "  status-gptsovits    查看 GPT-SoVITS 服务状态"
    echo ""
    echo "Fish-Speech 独立服务命令:"
    echo "  start-fishspeech    启动 Fish-Speech 独立服务"
    echo "  stop-fishspeech     停止 Fish-Speech 独立服务"
    echo "  restart-fishspeech  重启 Fish-Speech 独立服务"
    echo "  status-fishspeech   查看 Fish-Speech 服务状态"
    echo ""
    echo "FireRedTTS3 独立服务命令:"
    echo "  start-fireredtts3    （已下架 retired，不可用）"
    echo "  stop-fireredtts3     （已下架 retired，不可用）"
    echo "  restart-fireredtts3  （已下架 retired，不可用）"
    echo "  status-fireredtts3   （已下架 retired，不可用）"
    echo ""
    echo "Seed-VC 独立服务命令（音声转换）:"
    echo "  start-seedvc         启动 Seed-VC 独立服务"
    echo "  stop-seedvc          停止 Seed-VC 独立服务"
    echo "  restart-seedvc       重启 Seed-VC 独立服务"
    echo "  status-seedvc        查看 Seed-VC 服务状态"
    echo ""
    echo "MeanVC 独立服务命令（音声转换）:"
    echo "  start-meanvc         启动 MeanVC 独立服务"
    echo "  stop-meanvc          停止 MeanVC 独立服务"
    echo "  restart-meanvc       重启 MeanVC 独立服务"
    echo "  status-meanvc        查看 MeanVC 服务状态"
    echo ""
    echo "Vevo 独立服务命令（音声转换）:"
    echo "  start-vevo           启动 Vevo 独立服务"
    echo "  stop-vevo            停止 Vevo 独立服务"
    echo "  restart-vevo         重启 Vevo 独立服务"
    echo "  status-vevo          查看 Vevo 服务状态"
    echo ""
    echo "so-vits-svc 独立服务命令（歌声转换+训练）:"
    echo "  start-sovits         启动 so-vits-svc 独立服务"
    echo "  stop-sovits          停止 so-vits-svc 独立服务"
    echo "  restart-sovits       重启 so-vits-svc 独立服务"
    echo "  status-sovits        查看 so-vits-svc 服务状态"
    echo ""
    echo "AuK 独立服务命令（语音生成+编辑，腾讯混元开源）:"
    echo "  start-auk            （已下架 retired，不可用）"
    echo "  stop-auk             （已下架 retired，不可用）"
    echo "  restart-auk          （已下架 retired，不可用）"
    echo "  status-auk           （已下架 retired，不可用）"
    echo ""
    echo "YuE2 独立服务命令（歌词→完整歌曲生成）:"
    echo "  start-yue            启动 YuE2 独立服务"
    echo "  stop-yue             停止 YuE2 独立服务"
    echo "  restart-yue          重启 YuE2 独立服务"
    echo "  status-yue           查看 YuE2 服务状态"
    echo "  start-dasheng        启动 Dasheng-AudioGen 独立服务"
    echo "  stop-dasheng         停止 Dasheng-AudioGen 独立服务"
    echo "  restart-dasheng      重启 Dasheng-AudioGen 独立服务"
    echo "  status-dasheng       查看 Dasheng-AudioGen 服务状态"
    echo "  start-breeze         （已下架 retired，不可用）"
    echo "  stop-breeze          （已下架 retired，不可用）"
    echo "  restart-breeze       （已下架 retired，不可用）"
    echo "  status-breeze        （已下架 retired，不可用）"
    echo "  start-fcosyvoice     启动 Faster CosyVoice 独立服务"
    echo "  stop-fcosyvoice      停止 Faster CosyVoice 独立服务"
    echo "  restart-fcosyvoice   重启 Faster CosyVoice 独立服务"
    echo "  status-fcosyvoice    查看 Faster CosyVoice 服务状态"
    echo "  start-drama3         启动 Drama 3 独立服务"
    echo "  stop-drama3          停止 Drama 3 独立服务"
    echo "  restart-drama3       重启 Drama 3 独立服务"
    echo "  status-drama3        查看 Drama 3 服务状态"
    echo "  start-higgs          启动 Higgs TTS 3 独立服务"
    echo "  start-acemusic       （已下架 retired，不可用；请用 audiocpp_acemusic 引擎）"
    echo "  stop-higgs           停止 Higgs TTS 3 独立服务"
    echo "  restart-higgs        重启 Higgs TTS 3 独立服务"
    echo "  status-higgs         查看 Higgs TTS 3 服务状态"
    echo "  start-mingtts        （已下架 retired，不可用）"
    echo "  stop-mingtts         （已下架 retired，不可用）"
    echo "  restart-mingtts      （已下架 retired，不可用）"
    echo "  status-mingtts       （已下架 retired，不可用）"
    echo "  start-audiocpp       启动 audio.cpp 统一推理服务（29 模型显存轮换）"
    echo "  stop-audiocpp        停止 audio.cpp 服务"
    echo "  status-audiocpp      查看 audio.cpp 服务状态"
    echo "  start-voxcpm         启动 VoxCPM 独立服务"
    echo "  stop-voxcpm          停止 VoxCPM 独立服务"
    echo "  restart-voxcpm       重启 VoxCPM 独立服务"
    echo "  status-voxcpm        查看 VoxCPM 服务状态"
    echo "  start-dotstts        启动 dots.tts 独立服务"
    echo "  stop-dotstts         停止 dots.tts 独立服务"
    echo "  restart-dotstts      重启 dots.tts 独立服务"
    echo "  status-dotstts       查看 dots.tts 服务状态"
    echo "  start-qwen3tts       （已下架 retired，不可用）"
    echo "  stop-qwen3tts        （已下架 retired，不可用）"
    echo "  restart-qwen3tts     （已下架 retired，不可用）"
    echo "  status-qwen3tts      （已下架 retired，不可用）"
    echo "  start-indextts       启动 IndexTTS 独立服务"
    echo "  stop-indextts        停止 IndexTTS 独立服务"
    echo "  restart-indextts     重启 IndexTTS 独立服务"
    echo "  status-indextts      查看 IndexTTS 服务状态"
    echo ""
    echo "选项 (仅 start/restart 有效):"
    echo "  -h, --help       显示帮助信息"
    echo "  --host <地址>    服务主机地址 (默认: 0.0.0.0)"
    echo "  --port <端口>    服务端口 (默认: 8000)"
    echo "  --skip-check     跳过环境检查"
    echo "  --reload         开发模式(自动重载)"
    echo "  --offline        离线模式(禁用HuggingFace等外部资源访问)"
    echo ""
    echo "示例:"
    echo "  $0 start                     # 默认启动"
    echo "  $0 start --port 8080         # 指定端口启动"
    echo "  $0 start --reload            # 开发模式启动"
    echo "  $0 start --offline           # 离线模式启动"
    echo "  $0 stop                      # 停止服务"
    echo "  $0 restart                   # 重启服务"
    echo "  $0 status                    # 查看状态"
    echo "  $0 start-omnivoice           # 启动 OmniVoice 服务"
    echo "  $0 stop-omnivoice            # 停止 OmniVoice 服务"
    echo "  $0 status-omnivoice          # 查看 OmniVoice 状态"
    echo "  $0 start-seedvc              # 启动 Seed-VC 音声转换服务"
    echo "  $0 status-seedvc             # 查看 Seed-VC 状态"
    echo "  $0 start-meanvc              # 启动 MeanVC 音声转换服务"
    echo "  $0 status-meanvc             # 查看 MeanVC 状态"
    echo "  $0 start-vevo                # 启动 Vevo 音声转换服务"
    echo "  $0 status-vevo               # 查看 Vevo 状态"
    echo "  $0 start-sovits              # 启动 so-vits-svc 歌声转换服务"
    echo "  $0 status-sovits             # 查看 so-vits-svc 状态"
    echo "  $0 start-yue                 # 启动 YuE2 歌曲生成服务"
    echo "  $0 status-yue                # 查看 YuE2 状态"
    echo "  $0 start-dasheng             # 启动 Dasheng 音频生成服务"
    echo "  $0 status-dasheng            # 查看 Dasheng 状态"
    echo "  $0 start-fcosyvoice          # 启动 Faster CosyVoice 服务（vLLM 加速 CosyVoice3）"
    echo "  $0 status-fcosyvoice         # 查看 Faster CosyVoice 状态"
    echo "  $0 start-drama3              # 启动 Drama 3 服务（Fish Audio 35B MoE TTS，两卡懒加载）"
    echo "  $0 status-drama3             # 查看 Drama 3 状态"
    echo "  $0 start-higgs               # 启动 Higgs TTS 3 服务（Boson AI 4B 多语言 TTS，单卡懒加载）"
    echo "  $0 status-higgs              # 查看 Higgs TTS 3 状态"
    echo "  $0 start-voxcpm              # 启动 VoxCPM 服务（原主进程本地引擎）"
    echo "  $0 status-indextts           # 查看 IndexTTS 状态"
    exit 0
}

# 检查虚拟环境
check_venv() {
    print_step "检查虚拟环境..."
    if [ ! -d "$VENV_PATH" ]; then
        print_error "虚拟环境不存在: $VENV_PATH"
        echo "       请先创建虚拟环境: python -m venv .venv"
        exit 1
    fi
    print_success "虚拟环境存在: $VENV_PATH"
}

# 获取服务 PID
get_pid() {
    if [ -f "$PID_FILE" ]; then
        cat "$PID_FILE" 2>/dev/null
    fi
}

# 检查服务是否运行
is_running() {
    local pid
    pid=$(get_pid)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        # 进程存活，但还需确认端口真正在监听（否则是僵尸进程：活着但不监听端口）
        if [ -n "$(get_pid_by_port "$PORT")" ]; then
            return 0
        fi
        print_warn "主服务进程存活 (PID: $pid) 但端口 $PORT 未监听，判定为僵尸进程"
        return 1
    fi
    return 1
}

# 按端口查找实际监听的进程 PID（兜底用，不依赖 PID 文件）
# 用法: get_pid_by_port <port>
# 输出: 监听该端口的 PID（可能多个，空格分隔）；找不到则输出空
get_pid_by_port() {
    local port="$1"
    # 优先 ss（能解析监听 socket），退化为 fuser
    if command -v ss >/dev/null 2>&1; then
        ss -ltnp 2>/dev/null | grep -E "[:.]${port}\s" \
            | grep -oP 'pid=\K[0-9]+' | sort -u | tr '\n' ' '
    elif command -v fuser >/dev/null 2>&1; then
        fuser "${port}/tcp" 2>/dev/null | tr -s ' ' '\n' | grep -E '^[0-9]+$' | sort -u | tr '\n' ' '
    fi
}

# 清扫 supervisor worker 孤儿进程：supervisor 被 kill -9 后 worker 不死，
# 继续占着 GPU 显存。worker 特征：services/*_service.py --worker 进程。
# 用法: sweep_orphan_workers（全局 stop/start 前调用）
sweep_orphan_workers() {
    # 孤儿判定：--worker 进程的父进程不是本项目 supervisor（PPID=1 或已被 systemd 收养）
    # 注意 1：脚本顶部 set -e，pgrep 无匹配返回 1——命令替换的退出码在局部变量
    #   赋值中会让整个脚本静默退出，必须 || true。
    # 注意 2：grep 默认 BRE，"+" 是字面量加号——首轮实现这里写成了
    #   grep -q "…[a-z0-9_]+_service\.py"，永远匹配不上，活跃 worker 被误判
    #   为孤儿。必须 -E（ERE）。
    local orphans
    orphans=$(pgrep -f "services/[a-z0-9_]+_service\.py --worker" 2>/dev/null || true)
    [ -z "$orphans" ] && return 0
    local swept=""
    for pid in $orphans; do
        local ppid parent_cmd
        ppid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ' || true)
        parent_cmd=$(ps -o cmd= -p "$ppid" 2>/dev/null || true)
        # 父进程仍在、是本项目 *_service.py、且自身不是 --worker（即 supervisor），
        # 不算孤儿
        if [ -n "$parent_cmd" ] && \
           printf '%s' "$parent_cmd" | grep -qE "services/[a-z0-9_]+_service\.py" && \
           ! printf '%s' "$parent_cmd" | grep -q -- "--worker"; then
            continue
        fi
        stop_pid_group "$pid"
        swept="$swept $pid"
    done
    if [ -n "$swept" ]; then
        print_warn "已清扫 worker 孤儿进程:$swept"
    fi
}


# 安全进程组杀：先校验 PGID==PID 再组杀，否则只杀自身。
# 背景：supervisor 由裸 nohup 拉起时 PGID 是启动 shell 的组，kill -- -PID
# 要么打错组（No such process 被静默），要么误杀整个 start_server.sh 会话。
# worker 自身是 start_new_session（PGID=PID），组杀对 worker 天然成立。
# 用法: stop_pid_group <pid>
stop_pid_group() {
    local pid="$1"
    [ -z "$pid" ] && return 0
    local pgid
    pgid=$(ps -o pgid= -p "$pid" 2>/dev/null | tr -d ' ' || true)
    if [ -n "$pgid" ] && [ "$pgid" = "$pid" ]; then
        # 进程自成进程组（worker/setsid 起的进程）→ 组杀带走整棵子树
        stop_pid_group "$pid"
    else
        # PGID≠PID（裸 nohup 起，组是启动 shell 的）→ 只杀自身；
        # 其 worker 子进程由 supervisor lifespan 的 killpg 兜底
        kill "$pid" 2>/dev/null || true
    fi
}

# 强杀版本（10s 优雅等待超时后用）
stop_pid_group_kill() {
    local pid="$1"
    [ -z "$pid" ] && return 0
    local pgid
    pgid=$(ps -o pgid= -p "$pid" 2>/dev/null | tr -d ' ' || true)
    if [ -n "$pgid" ] && [ "$pgid" = "$pid" ]; then
        stop_pid_group_kill "$pid"
    else
        kill -9 "$pid" 2>/dev/null || true
    fi
}

# 停止一个 PID：先 TERM 优雅终止，超时后 KILL 强杀
# 用法: stop_pid <pid> [label]
stop_pid() {
    local pid="$1"
    local label="${2:-进程}"
    [ -z "$pid" ] && return 1
    kill -0 "$pid" 2>/dev/null || return 0   # 已不在则跳过

    print_step "正在停止 ${label} (PID: ${pid})..."
    kill "$pid" 2>/dev/null || true
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt 10 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "${label} 已停止"
            return 0
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/10 秒" "${spin:$((count % 10)):1}" "$count"
    done
    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    kill -9 "$pid" 2>/dev/null || true
    sleep 1
    if kill -0 "$pid" 2>/dev/null; then
        print_warn "${label} 强制停止仍失败 (PID: ${pid}，可能无权限)"
        return 1
    fi
    print_success "${label} 已强制停止"
    return 0
}

# 启动前清理：杀掉 PID 文件指向的僵尸进程 + 占用目标端口的孤儿进程
# 用法: _cleanup_before_start <pid_file> <port> <label> [sid]（详见函数内注释）
# 进程归属校验：PID 的命令行须含本服务真实脚本路径，防 PID 复用误杀无关进程。
# 复检二轮：旧实现按裸 sid 子串匹配（*"yue"* 会命中任何含 yue 的无关进程），
# 且 19 处旧内联调用传入的是显示名（"OmniVoice"/"GPT-SoVITS"），与命令行
# （omnivoice_service.py）大小写/连字符都不匹配，归属判断整体失效。
# 改为：优先取 catalog 声明的 script 字段精确匹配，退化为 <sid>_service.py 模式。
pid_belongs_to_svc() {
    # 进程归属校验（复检三轮收口，两层判定缺一不可：
    #   1) /proc/<pid>/exe 是 Python 解释器（python/python3.* 家族，含各 venv）；
    #      vi/grep 等宿主（vim.basic/grep）直接排除；
    #   2) /proc/<pid>/cmdline 按 NUL 分割为 argv，跳过 argv[0] 与选项参数后，
    #      首个非选项参数是**主脚本位置**（真实服务形态 python [选项] <脚本> [参数]）：
    #      若它是 "-m" 的取值 → 工具宿主（py_compile/pytest 等），排除；
    #      否则规范化（readlink -f，相对路径基于 SCRIPT_DIR）后须与
    #      服务真实脚本绝对路径（catalog script 字段）完全相等。
    # 已验证六场景矩阵：真实 spawn 绝对/相对路径→匹配；vi/py_compile/pytest/
    # 无关 python→不匹配。
    local pid="$1" sid="$2"
    [ -n "$pid" ] || return 1
    [ -r "/proc/${pid}/cmdline" ] || return 1

    # 第一层：可执行文件必须是 Python 解释器
    local exe
    exe=$(readlink -f "/proc/${pid}/exe" 2>/dev/null)
    [ -z "$exe" ] && return 1
    case "$(basename "$exe")" in
        python|python3|python3.*) ;;
        *) return 1 ;;
    esac

    # 第二层：主脚本形态判定（复检三轮收口——参数级全等挡不住 pytest：
    # pytest 也是 python 宿主且把脚本路径作为独立参数）。
    # 真实服务进程形态：python [选项...] <主脚本.py> [业务参数...]
    # 工具宿主形态：    python -m <工具> <脚本路径>（-m 后的一切属于工具参数）
    # 规则：跳过 argv[0]，逐个跳过 "-" 开头的选项；首个非选项参数若是 "-m"
    # 的取值（工具名）则排除；否则该参数规范化后须与脚本绝对路径全等。
    local script_rel expected
    script_rel=$(svc_meta "$sid" script 2>/dev/null)
    [ -z "$script_rel" ] && script_rel="services/${sid}_service.py"
    expected=$(readlink -f "${SCRIPT_DIR}/${script_rel}" 2>/dev/null)
    [ -z "$expected" ] && return 1

    local arg canon argv_raw first=1 seen_m=0
    argv_raw=$(tr '\0' '\n' < "/proc/${pid}/cmdline" 2>/dev/null)
    [ -z "$argv_raw" ] && return 1
    while IFS= read -r arg; do
        [ -z "$arg" ] && continue
        if [ "$first" = "1" ]; then
            first=0
            continue   # 跳过 argv[0]（解释器路径）
        fi
        if [ "$seen_m" = "1" ]; then
            return 1   # -m <工具>：脚本只是工具参数，非本服务进程
        fi
        case "$arg" in
            -m) seen_m=1; continue ;;
            -*) continue ;;       # 解释器选项（-u/-B/-c 等）
        esac
        # 首个非选项参数 = 主脚本
        case "$arg" in
            /*) canon=$(readlink -f "$arg" 2>/dev/null) ;;
            */*) canon=$(readlink -f "${SCRIPT_DIR}/${arg}" 2>/dev/null) ;;
            *)   return 1 ;;      # 裸文件名不是本仓库服务的启动形态
        esac
        [ "$canon" = "$expected" ] && return 0
        return 1                  # 主脚本不是本服务 → 不归属
    done <<< "$argv_raw"
    return 1
}

# 用法: _cleanup_before_start <pid_file> <port> <label> [sid]
#   label 仅用于日志显示；sid（规范服务 id）用于归属校验。
#   复检二轮：19 处旧内联调用第三参传的是显示名（"OmniVoice"/"GPT-SoVITS"），
#   与命令行（omnivoice_service.py）大小写/连字符不匹配，归属判断整体失效。
#   无第四参时从 pid_file 路径反推（run/<sid>.pid）。
_cleanup_before_start() {
    local pid_file="$1"
    local port="$2"
    local label="$3"
    local sid="${4:-$(basename "$pid_file" .pid 2>/dev/null)}"

    # 1. PID 文件指向的进程若存活、归属本服务、且端口未监听 → 僵尸，杀掉
    if [ -f "$pid_file" ]; then
        local fpid
        fpid=$(cat "$pid_file" 2>/dev/null)
        if [ -n "$fpid" ] && kill -0 "$fpid" 2>/dev/null; then
            if [ -z "$(get_pid_by_port "$port")" ]; then
                if pid_belongs_to_svc "$fpid" "$sid"; then
                    print_warn "${label} PID ${fpid} 存活但端口 ${port} 未监听，清理僵尸进程..."
                    stop_pid "$fpid" "${label}僵尸进程"
                else
                    print_warn "${label} PID ${fpid} 存活但不属于本服务（疑似 PID 复用），跳过清理仅移除 pidfile"
                fi
            fi
        fi
        rm -f "$pid_file"
    fi

    # 2. 端口仍被占用且归属本服务 → 孤儿进程，按端口杀；不属于本服务的占用者不动（人工排查）
    local port_pids
    port_pids=$(get_pid_by_port "$port")
    if [ -n "$port_pids" ]; then
        local owned=""
        for ppid in $port_pids; do
            pid_belongs_to_svc "$ppid" "$sid" && owned="$owned $ppid"
        done
        if [ -n "$owned" ]; then
            print_warn "${label} 端口 ${port} 被本服务孤儿进程占用，清理:${owned}"
            for ppid in $owned; do
                stop_pid "$ppid" "${label}孤儿进程"
            done
        else
            print_warn "${label} 端口 ${port} 被非本服务进程占用，不做自动清理，请人工排查: ${port_pids}"
        fi
    fi
}

# 检查 transformers 多版本环境
check_transformers_versions() {
    print_step "检查 transformers 多版本环境..."

    local tf_errors=0
    local tf_warnings=0

    # --- 辅助：用 Python 做版本比较 ---
    _version_check() {
        # 用法: _version_check <actual> <op> <expected>
        # 返回 0 表示满足条件，1 表示不满足
        # 先探测 packaging 是否可用，不可用时给出明确提示，避免 ImportError 被
        # 2>/dev/null 吞掉后误判为"版本不满足条件"
        if ! python -c "import packaging" 2>/dev/null; then
            print_warn "packaging 库不可用，无法做精确版本比较" >&2
            return 1
        fi
        python -c "from packaging.version import Version; v=Version('$1'); exit(0 if v $2 Version('$3') else 1)" 2>/dev/null
    }

    # ================================================================
    # 1. 全局 transformers — 宽松检查: >= 4.57.0, < 5.0.0
    #    Qwen3TTS 运行时也会检查，这里只是提前预警
    # ================================================================
    local ACTUAL_GLOBAL=$(python -c "import transformers; print(transformers.__version__)" 2>/dev/null)
    if [ -z "$ACTUAL_GLOBAL" ]; then
        print_error "全局 transformers: 未安装或导入失败"
        tf_errors=$((tf_errors + 1))
    elif _version_check "$ACTUAL_GLOBAL" ">=" "5.0.0"; then
        print_error "全局 transformers: $ACTUAL_GLOBAL (不允许 5.x — 会破坏 Qwen3TTS/VoxCPM 等)"
        print_info "请降级: pip install 'transformers>=4.57.0,<5.0.0'"
        tf_errors=$((tf_errors + 1))
    elif _version_check "$ACTUAL_GLOBAL" ">=" "4.57.0"; then
        print_success "全局 transformers: $ACTUAL_GLOBAL (主服务 — Qwen3TTS/VoxCPM/ChatTTS等)"
    else
        print_warn "全局 transformers: $ACTUAL_GLOBAL (建议 >= 4.57.0 — Qwen3TTS 需要 4.57+)"
        tf_warnings=$((tf_warnings + 1))
    fi

    # ================================================================
    # 2. lib/transformers4 — 严格锁定: == 4.51.3
    #    PilotTTS 上限 4.52.4，CosyVoice tokenizer 在 4.52+ 出问题
    # ================================================================
    local EXPECTED_TF4="4.51.3"
    local TF4_PATH="$SCRIPT_DIR/lib/transformers4"
    if [ ! -d "$TF4_PATH" ]; then
        print_error "lib/transformers4: 目录不存在 (CosyVoice/PilotTTS/GPT-SoVITS 需要)"
        print_info "请执行: pip install --target $TF4_PATH transformers==$EXPECTED_TF4"
        tf_errors=$((tf_errors + 1))
    else
        local ACTUAL_TF4=$(PYTHONPATH="$TF4_PATH" python -c "import transformers; print(transformers.__version__)" 2>/dev/null)
        if [ -z "$ACTUAL_TF4" ]; then
            print_error "lib/transformers4: 无法加载 transformers 模块"
            tf_errors=$((tf_errors + 1))
        elif [ "$ACTUAL_TF4" != "$EXPECTED_TF4" ]; then
            if _version_check "$ACTUAL_TF4" ">" "$EXPECTED_TF4"; then
                print_error "lib/transformers4: $ACTUAL_TF4 (期望 $EXPECTED_TF4 — >= 4.52 会破坏 CosyVoice tokenizer)"
                print_info "请降级: pip install --target $TF4_PATH transformers==$EXPECTED_TF4 --force-reinstall"
                tf_errors=$((tf_errors + 1))
            else
                print_warn "lib/transformers4: $ACTUAL_TF4 (期望 $EXPECTED_TF4 — 版本偏低，可能缺失功能)"
                tf_warnings=$((tf_warnings + 1))
            fi
        else
            print_success "lib/transformers4: $ACTUAL_TF4 (CosyVoice/PilotTTS/GPT-SoVITS)"
        fi
    fi

    # ================================================================
    # 3. lib/transformers5 — 宽松检查: >= 5.3.0
    #    OmniVoice 对 5.x 子版本不敏感
    # ================================================================
    local EXPECTED_TF5_MIN="5.3.0"
    local TF5_PATH="$SCRIPT_DIR/lib/transformers5"
    if [ ! -d "$TF5_PATH" ]; then
        print_error "lib/transformers5: 目录不存在 (OmniVoice 需要)"
        print_info "请执行: pip install --target $TF5_PATH 'transformers>=5.3.0'"
        tf_errors=$((tf_errors + 1))
    else
        local ACTUAL_TF5=$(PYTHONPATH="$TF5_PATH" python -c "import transformers; print(transformers.__version__)" 2>/dev/null)
        if [ -z "$ACTUAL_TF5" ]; then
            print_error "lib/transformers5: 无法加载 transformers 模块"
            tf_errors=$((tf_errors + 1))
        elif _version_check "$ACTUAL_TF5" ">=" "$EXPECTED_TF5_MIN"; then
            print_success "lib/transformers5: $ACTUAL_TF5 (OmniVoice)"
        else
            print_warn "lib/transformers5: $ACTUAL_TF5 (建议 >= $EXPECTED_TF5_MIN — OmniVoice 需要 5.x)"
            tf_warnings=$((tf_warnings + 1))
        fi
    fi

    # ================================================================
    # 汇总
    # ================================================================
    if [ $tf_errors -gt 0 ] || [ $tf_warnings -gt 0 ]; then
        echo ""
    fi
    if [ $tf_errors -gt 0 ]; then
        print_error "transformers 版本环境存在 $tf_errors 个错误，相关服务将无法启动"
        echo ""
    elif [ $tf_warnings -gt 0 ]; then
        print_warn "transformers 版本环境存在 $tf_warnings 个警告，部分功能可能异常"
        echo ""
    else
        print_success "transformers 多版本环境检查通过"
    fi
}

# 启动服务
do_start() {
    echo ""
    echo "========================================"
    echo "      VersTTS 服务启动"
    echo "========================================"
    echo ""

    # 清扫 worker 孤儿（上次异常退出遗留的 --worker 进程，占着整卡显存
    # 会拖垮本轮动态选卡）
    sweep_orphan_workers

    # 动态解析 GPU 分配（auto → 按空闲显存选最空卡）
    resolve_all_gpus

    # 检查是否已在运行
    if is_running; then
        local current_pid=$(get_pid)
        print_warn "服务已在运行中"
        print_info "当前PID: $current_pid"
        print_info "访问地址: http://$HOST:$PORT"
        echo ""
        echo "如需重启，请使用: $0 restart"
        exit 0
    fi

    print_step "检查运行环境..."
    check_venv

    print_step "激活虚拟环境..."
    source "$VENV_PATH/bin/activate"
    print_success "虚拟环境已激活"

    # 子服务 import backend.config 需要 JWT 密钥，缺密钥会启动即退出（#153）
    _ensure_jwt_secret

    # 加载离线模式环境变量
    if [ "$OFFLINE_MODE" = true ] && [ -f "$ENV_FILE" ]; then
        print_step "加载离线模式环境变量..."
        source "$ENV_FILE"
        print_success "离线模式已启用 (HuggingFace离线)"
    fi

    # 导出环境变量供 Python 后端使用
    export HOST
    export PORT
    export OMNIVOICE_HOST
    export OMNIVOICE_PORT
    export COSYVOICE_HOST
    export COSYVOICE_PORT
    export PILOTTS_HOST
    export PILOTTS_PORT
    export GPTSOVITS_HOST
    export GPTSOVITS_PORT
    export FISHSPEECH_HOST
    export FISHSPEECH_PORT
    export FIREREDTTS3_HOST
    export FIREREDTTS3_PORT
    export SEEDVC_HOST
    export SEEDVC_PORT
    export MEANVC_HOST
    export MEANVC_PORT
    export VEVO_HOST
    export VEVO_PORT
    export SOVITS_HOST
    export SOVITS_PORT
    export MODELS_DIR
    export OUTPUTS_DIR
    export LOGS_DIR
    export SPEAKERS_DIR
    export LOG_LEVEL
    export LOG_MAX_SIZE
    export LOG_BACKUP_COUNT
    export TRANSFORMERS_OFFLINE
    export HF_HUB_OFFLINE
    export PRELOAD_MODELS
    # PRELOAD_<大写服务名>：supervisor 启动期预热（backend/core/service_supervisor.py）
    # 变量定义统一在脚本顶部默认值区；这里全量 export 给子进程。
    # PILOTTS 是历史名（pilottts 服务双 T），supervisor 做了别名兼容。
    export PRELOAD_OMNIVOICE
    export PRELOAD_COSYVOICE
    export PRELOAD_PILOTTS
    export PRELOAD_GPTSOVITS
    export PRELOAD_FISHSPEECH
    export PRELOAD_FIREREDTTS3
    export PRELOAD_VOXCPM
    export PRELOAD_DOTSTTS
    export PRELOAD_QWEN3TTS
    export PRELOAD_INDEXTTS
    export PRELOAD_SEEDVC
    export PRELOAD_MEANVC
    export PRELOAD_VEVO
    export PRELOAD_SOVITS
    export PRELOAD_AUK
    export PRELOAD_YUE
    export PRELOAD_DASHENG
    export PRELOAD_BREEZE
    export PRELOAD_MINGTTS
    export IDLE_TIMEOUT
    export HEARTBEAT_INTERVAL

    # ========== CAS 认证配置 ==========
    # 代理验密码：用公司 CAS 账号（tplogin.tp-link.com.cn）统一登录。
    # 详见 cas-auth-tts-integration-guide.md。
    export VERSTTS_CAS_ENABLED="${VERSTTS_CAS_ENABLED:-true}"
    export VERSTTS_CAS_SERVER_URL="${VERSTTS_CAS_SERVER_URL:-https://tplogin.tp-link.com.cn}"
    export VERSTTS_JWT_EXPIRE_MINUTES="${VERSTTS_JWT_EXPIRE_MINUTES:-1440}"
    # JWT 签名密钥（评审 #153：禁止使用源码内默认值，未注入即拒启）。
    # 优先级：环境变量 VERSTTS_JWT_SECRET_KEY > 持久化文件 .jwt_secret > 自动生成并持久化。
    # 自动生成保证开箱即用且重启后密钥稳定（已签发的 token 不会失效）；
    # 生产部署可用环境变量注入自定义密钥覆盖。
    if [ -z "${VERSTTS_JWT_SECRET_KEY:-}" ]; then
        if [ -f "$JWT_SECRET_FILE" ]; then
            VERSTTS_JWT_SECRET_KEY=$(cat "$JWT_SECRET_FILE" 2>/dev/null)
        fi
        if [ -z "${VERSTTS_JWT_SECRET_KEY:-}" ]; then
            print_step "首次启动：自动生成 JWT 签名密钥并持久化到 $JWT_SECRET_FILE ..."
            VERSTTS_JWT_SECRET_KEY=$(python -c "import secrets; print(secrets.token_urlsafe(64))" 2>/dev/null || head -c 64 /dev/urandom | base64 | tr -d '\n=')
            ( umask 077; printf '%s' "$VERSTTS_JWT_SECRET_KEY" > "$JWT_SECRET_FILE" ) || {
                print_error "无法写入 JWT 密钥文件 $JWT_SECRET_FILE，拒绝启动" >&2
                exit 1
            }
            print_success "JWT 密钥已生成并持久化（权限 600，已 gitignore）"
        fi
    fi
    export VERSTTS_JWT_SECRET_KEY
    # 管理员邮箱白名单（逗号分隔），仅此名单内邮箱具备管理权限。
    # 管理员可取消/删除/重试/查看任意用户的任务。可被环境变量覆盖。
    export VERSTTS_ADMIN_EMAILS="${VERSTTS_ADMIN_EMAILS:-zhouchenghao@tp-link.com.cn}"

    # 主服务地址（供独立服务注册/心跳/驱逐使用）
    export MAIN_HOST="127.0.0.1"
    export MAIN_PORT="$PORT"

    # 检查 Python
    PYTHON_VERSION=$(python --version 2>&1)
    print_info "Python 版本: $PYTHON_VERSION"

    # 检查 CUDA
    print_step "检查 GPU 状态..."
    python -c "
import torch
if torch.cuda.is_available():
    print(f'  CUDA 可用: ✓')
    print(f'  CUDA 版本: {torch.version.cuda}')
    print(f'  GPU 设备: {torch.cuda.get_device_name(0)}')
    print(f'  GPU 数量: {torch.cuda.device_count()}')
    print(f'  GPU 显存: {torch.cuda.get_device_properties(0).total_memory / 1024**3:.1f} GB')
else:
    print('  CUDA 可用: ✗')
    print('  警告: CUDA 不可用，将使用 CPU 模式')
" 2>/dev/null || print_warn "CUDA 检查失败"

    # ========== transformers 版本检查 ==========
    check_transformers_versions

    # ========== 模型文件检查 ==========
    print_step "检查模型文件..."

    local MODELS_ABS_DIR="$SCRIPT_DIR/$MODELS_DIR"
    local model_errors=0

    # --- GPT-SoVITS ---
    local GS_DIR="$MODELS_ABS_DIR/GPT-SoVITS"
    local gs_ok=true
    # BERT & HuBERT
    [ -f "$GS_DIR/chinese-roberta-wwm-ext-large/config.json" ] || { print_warn "缺失: $GS_DIR/chinese-roberta-wwm-ext-large/"; gs_ok=false; }
    [ -f "$GS_DIR/chinese-hubert-base/config.json" ] || { print_warn "缺失: $GS_DIR/chinese-hubert-base/"; gs_ok=false; }
    # v1
    [ -f "$GS_DIR/s1bert25hz-2kh-longer-epoch=68e-step=50232.ckpt" ] || { print_warn "缺失: $GS_DIR/s1bert25hz-2kh-longer-epoch=68e-step=50232.ckpt"; gs_ok=false; }
    [ -f "$GS_DIR/s2G488k.pth" ] || { print_warn "缺失: $GS_DIR/s2G488k.pth"; gs_ok=false; }
    # v2
    [ -f "$GS_DIR/gsv-v2final-pretrained/s1bert25hz-5kh-longer-epoch=12-step=369668.ckpt" ] || { print_warn "缺失: $GS_DIR/gsv-v2final-pretrained/s1bert25hz-5kh-longer-epoch=12-step=369668.ckpt"; gs_ok=false; }
    [ -f "$GS_DIR/gsv-v2final-pretrained/s2G2333k.pth" ] || { print_warn "缺失: $GS_DIR/gsv-v2final-pretrained/s2G2333k.pth"; gs_ok=false; }
    # v2Pro/v2ProPlus/v3/v4 共用 s1v3.ckpt
    [ -f "$GS_DIR/s1v3.ckpt" ] || { print_warn "缺失: $GS_DIR/s1v3.ckpt"; gs_ok=false; }
    [ -f "$GS_DIR/v2Pro/s2Gv2Pro.pth" ] || { print_warn "缺失: $GS_DIR/v2Pro/s2Gv2Pro.pth"; gs_ok=false; }
    [ -f "$GS_DIR/v2Pro/s2Gv2ProPlus.pth" ] || { print_warn "缺失: $GS_DIR/v2Pro/s2Gv2ProPlus.pth"; gs_ok=false; }
    [ -f "$GS_DIR/s2Gv3.pth" ] || { print_warn "缺失: $GS_DIR/s2Gv3.pth"; gs_ok=false; }
    [ -f "$GS_DIR/gsv-v4-pretrained/s2Gv4.pth" ] || { print_warn "缺失: $GS_DIR/gsv-v4-pretrained/s2Gv4.pth"; gs_ok=false; }
    # SV 模型
    [ -f "$GS_DIR/sv/pretrained_eres2netv2w24s4ep4.ckpt" ] || { print_warn "缺失: $GS_DIR/sv/pretrained_eres2netv2w24s4ep4.ckpt"; gs_ok=false; }
    # G2PW 多音字模型（中文必需，缺失会触发联网下载，离线环境会失败）
    [ -d "$GS_DIR/G2PWModel" ] || { print_warn "缺失: $GS_DIR/G2PWModel/ (中文多音字模型，缺失将联网下载)"; gs_ok=false; }
    if $gs_ok; then print_success "GPT-SoVITS: 模型完整 (v1/v2/v2Pro/v2ProPlus/v3/v4)"; else model_errors=$((model_errors + 1)); fi

    # --- OmniVoice ---
    local OV_DIR="$MODELS_ABS_DIR/OmniVoice"
    if [ -f "$OV_DIR/config.json" ] && [ -f "$OV_DIR/model.safetensors" ]; then
        print_success "OmniVoice: 模型完整"
    else
        print_warn "OmniVoice: 模型不完整"
        [ ! -f "$OV_DIR/config.json" ] && print_warn "缺失: $OV_DIR/config.json"
        [ ! -f "$OV_DIR/model.safetensors" ] && print_warn "缺失: $OV_DIR/model.safetensors"
        model_errors=$((model_errors + 1))
    fi

    # --- CosyVoice ---
    local CV_DIR="$MODELS_ABS_DIR/CosyVoice/Fun-CosyVoice3-0.5B"
    if [ -d "$CV_DIR" ] && [ -f "$CV_DIR/config.json" ]; then
        print_success "CosyVoice: 模型完整"
    else
        print_warn "CosyVoice: 模型不完整"
        [ ! -d "$CV_DIR" ] && print_warn "缺失: $CV_DIR/"
        [ -d "$CV_DIR" ] && [ ! -f "$CV_DIR/config.json" ] && print_warn "缺失: $CV_DIR/config.json"
        model_errors=$((model_errors + 1))
    fi

    # --- PilotTTS ---
    local PT_DIR="$MODELS_ABS_DIR/PilotTTS"
    local pt_ok=true
    [ -f "$PT_DIR/pilot_tts.pt" ] || { print_warn "缺失: $PT_DIR/pilot_tts.pt"; pt_ok=false; }
    [ -d "$PT_DIR/Qwen3-0.6B" ] || { print_warn "缺失: $PT_DIR/Qwen3-0.6B/"; pt_ok=false; }
    [ -d "$PT_DIR/w2v-bert-2.0" ] || { print_warn "缺失: $PT_DIR/w2v-bert-2.0/"; pt_ok=false; }
    if $pt_ok; then print_success "PilotTTS: 模型完整"; else model_errors=$((model_errors + 1)); fi

    # --- wenet ASR ---
    local WN_DIR="$MODELS_ABS_DIR/wenet/wenetspeech"
    if [ -f "$WN_DIR/final.pt" ] && [ -f "$WN_DIR/train.yaml" ]; then
        print_success "wenet ASR: 模型完整"
    else
        print_warn "wenet ASR: 模型不完整 (不影响核心TTS功能)"
        [ ! -f "$WN_DIR/final.pt" ] && print_warn "缺失: $WN_DIR/final.pt"
        [ ! -f "$WN_DIR/train.yaml" ] && print_warn "缺失: $WN_DIR/train.yaml"
    fi

    # --- FireRedTTS3 ---
    # 模型目录 models/fireredtts/，懒加载按需切换 Base/Instruct：
    #   共享: redae/ + text_tokenizer/
    #   Base:    fireredtts3_base/ + campp/campplus_voxceleb.bin（克隆）
    #   Instruct: fireredtts3_instruct/（音色设计/语义编辑/声学编辑）
    local FR3_DIR="$MODELS_ABS_DIR/fireredtts"
    local fr3_ok=true
    # 共享组件（Base 与 Instruct 都需要）
    [ -f "$FR3_DIR/redae/config.json" ] && [ -f "$FR3_DIR/redae/model.safetensors" ] || { print_warn "缺失: $FR3_DIR/redae/ (RedAE，Base/Instruct 共享)"; fr3_ok=false; }
    [ -f "$FR3_DIR/text_tokenizer/tokenizer.json" ] && [ -f "$FR3_DIR/text_tokenizer/vocab.json" ] || { print_warn "缺失: $FR3_DIR/text_tokenizer/ (文本分词器，Base/Instruct 共享)"; fr3_ok=false; }
    # Base 克隆
    [ -f "$FR3_DIR/fireredtts3_base/config.json" ] && [ -f "$FR3_DIR/fireredtts3_base/model.safetensors" ] || { print_warn "缺失: $FR3_DIR/fireredtts3_base/ (Base 克隆模型)"; fr3_ok=false; }
    [ -f "$FR3_DIR/campp/campplus_voxceleb.bin" ] || { print_warn "缺失: $FR3_DIR/campp/campplus_voxceleb.bin (说话人提取，Base 克隆需要)"; fr3_ok=false; }
    # Instruct（音色设计/语义编辑/声学编辑）
    [ -f "$FR3_DIR/fireredtts3_instruct/config.json" ] && [ -f "$FR3_DIR/fireredtts3_instruct/model.safetensors" ] || { print_warn "缺失: $FR3_DIR/fireredtts3_instruct/ (Instruct 编辑模型)"; fr3_ok=false; }
    if $fr3_ok; then print_success "FireRedTTS3: 模型完整 (Base 克隆 + Instruct 编辑)"; else model_errors=$((model_errors + 1)); fi

    if [ $model_errors -gt 0 ]; then
        print_warn "部分模型文件缺失，对应服务可能无法正常推理"
    fi

    # 创建必要目录
    print_step "创建必要目录..."
    mkdir -p "$SCRIPT_DIR/outputs"
    mkdir -p "$SCRIPT_DIR/uploads"
    mkdir -p "$SCRIPT_DIR/logs/main" "$SCRIPT_DIR/logs/services"
    mkdir -p "$SCRIPT_DIR/records"
    mkdir -p "$SCRIPT_DIR/run"
    print_success "目录检查完成"

    # 清理旧版平铺日志（日志重构前散落在 logs/ 根目录的文件）。
    # 这些文件已不再产生（新日志写 logs/main/ 与 logs/services/），
    # 留下会造成 tail-all.sh 误聚合与查看混乱，启动时一次性清除。
    # 仅删确切已知旧文件名，不做通配删除以免误伤。
    local _legacy_logs=(
        "app.log" "audit.log" "server.log"
        "cosyvoice_service.log" "gptsovits_service.log" "pilottts_service.log"
        "omnivoice_service.log" "fishspeech.log" "fishspeech_service.log"
        "fireredtts3_service.log"
    )
    local _removed=0
    for _lf in "${_legacy_logs[@]}"; do
        local _path="$SCRIPT_DIR/logs/$_lf"
        if [ -f "$_path" ]; then
            rm -f "$_path" && _removed=$((_removed + 1))
        fi
    done
    [ $_removed -gt 0 ] && print_info "已清理 $_removed 个旧版平铺日志文件"

    # Vue 前端产物检查：dist/ 缺失时 /app 整站 404（backend/main.py 只在
    # dist 存在时挂载），必须显式提示而不是让用户对着 404 猜
    if [ ! -f "$SCRIPT_DIR/frontend-vue/dist/index.html" ]; then
        print_warn "frontend-vue/dist 不存在：本次启动只有 API，没有前端界面"
        print_info "构建前端: cd frontend-vue && npm install --cache /tmp && npm run build"
    fi

    # 构建启动命令
    local protocol="http"
    local cmd=(python -m uvicorn backend.main:app --host "$HOST" --port "$PORT")
    
    # HTTPS 配置
    if [ -n "$SSL_CERT" ] && [ -n "$SSL_KEY" ]; then
        if [ ! -f "$SSL_CERT" ]; then
            print_error "SSL 证书不存在: $SSL_CERT"
            print_info "生成自签名证书: openssl req -x509 -newkey rsa:2048 -keyout $SSL_KEY -out $SSL_CERT -days 365 -nodes"
            exit 1
        fi
        if [ ! -f "$SSL_KEY" ]; then
            print_error "SSL 私钥不存在: $SSL_KEY"
            exit 1
        fi
        cmd+=(--ssl-certfile "$SSL_CERT" --ssl-keyfile "$SSL_KEY")
        protocol="https"
        print_info "HTTPS 模式: 已启用"
        print_info "证书文件: $SSL_CERT"
    fi
    
    if [ "$RELOAD" = true ]; then
        cmd+=(--reload)
        print_info "开发模式: 已启用自动重载"
    fi
    
    # 导出协议变量和并发配置
    export SERVER_PROTOCOL="$protocol"
    export MAX_CONCURRENT_MODELS="$MAX_CONCURRENT_MODELS"

    echo ""
    print_step "启动 Uvicorn 服务..."
    print_info "命令: ${cmd[*]}"
    print_info "GPU设备: $MAIN_GPUS (多卡可见)"
    print_info "日志文件: $LOG_FILE"
    print_info "预加载模型: $PRELOAD_MODELS"
    print_info "最大并发模型数: $MAX_CONCURRENT_MODELS"
    print_info "引擎槽位: $ENGINE_GPU_SLOTS"
    echo ""

    # 后台启动并记录 PID
    # CUDA_VISIBLE_DEVICES 设为 4 张卡（逗号分隔），主进程内 cuda:0..3 经重映射对应这 4 卡。
    # GPU_ID 取第一张卡（兼容旧代码回退）。
    cd "$SCRIPT_DIR"

    # 启动前检查端口是否已被占用（防止 PID 文件脱节时新进程因端口冲突退出）
    local existing_pids
    existing_pids=$(get_pid_by_port "$PORT")
    if [ -n "$existing_pids" ]; then
        local file_pid
        file_pid=$(get_pid)
        print_warn "端口 ${PORT} 已被占用 (PID: ${existing_pids})"
        for epid in $existing_pids; do
            if [ "$epid" = "$file_pid" ]; then
                print_info "  PID ${epid} 与 PID 文件一致，先停止旧实例..."
            else
                print_info "  PID ${epid} 不在 PID 文件中（孤儿进程），清理..."
            fi
            stop_pid "$epid" "占用端口的进程"
        done
        rm -f "$PID_FILE"
        # 确认端口已释放
        existing_pids=$(get_pid_by_port "$PORT")
        if [ -n "$existing_pids" ]; then
            print_error "端口 ${PORT} 仍被占用 (PID: ${existing_pids})，无法启动新服务。请手动终止后重试。"
            exit 1
        fi
        print_success "端口 ${PORT} 已释放，继续启动..."
    fi

    rotate_stdout_log "$LOG_STDOUT_FILE"
    CUDA_VISIBLE_DEVICES="$MAIN_GPUS" GPU_ID="$SLOT0_GPU" nohup "${cmd[@]}" >> "$LOG_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$PID_FILE"

    print_step "等待服务启动 (PID: $new_pid)..."
    echo ""

    # 构建健康检查 URL
    local health_url="${protocol}://$HOST:$PORT/health"
    local curl_opts="-s"
    if [ "$protocol" = "https" ]; then
        curl_opts="-sk"  # -k: 跳过 SSL 证书验证（自签名证书）
    fi

    # 等待服务启动
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt 60 ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl $curl_opts "$health_url" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "      服务启动成功"
                echo "========================================"
                print_success "主服务状态: 运行中 (PID: $new_pid)"
                print_info "服务地址: ${protocol}://$HOST:$PORT"
                print_info "API文档:  ${protocol}://$HOST:$PORT/docs"
                print_info "前端页面: ${protocol}://$HOST:$PORT"
                print_info "日志文件: $LOG_FILE"
                echo ""

                # 自动启动 OmniVoice 独立服务
                echo "----------------------------------------"
                # P5（统一集群管理）：do_start 内联启动序列跳过 catalog 标记 retired 的服务
                # （2026-12-18 事故：restart-main 把已下架的 6 服务全部拉活，多占 ~3.5GB 内存）
                # 评审 2567602 #1565 高危：解析失败（catalog 缺失/venv 异常/yaml 错误）
                # 会被 2>/dev/null 静默吞掉，_RETIRED_SVC 变空导致已下架服务被
                # 重新常驻拉起（正是要修复的 2026-12-18 事故场景）。加前置校验
                # 与失败终止：宁可拒绝启动也不静默放行。
                if [ ! -f "$SCRIPT_DIR/services/catalog.yaml" ] || [ ! -x "$SCRIPT_DIR/.venv/bin/python" ]; then
                    print_error "服务目录或 venv 解释器不可用，无法识别已下架服务，终止启动"
                    exit 1
                fi
                if ! _RETIRED_SVC=$("$SCRIPT_DIR/.venv/bin/python" -c "
import yaml
data = yaml.safe_load(open('$SCRIPT_DIR/services/catalog.yaml'))
print(','.join(s['id'] for s in data['services'] if s.get('kind') == 'retired'))
"); then
                    print_error "解析 services/catalog.yaml 失败，已下架服务可能被误启动，终止启动流程"
                    exit 1
                fi
                print_info "已下架服务（不启动）: ${_RETIRED_SVC:-无}"

                # P5+（按需启动，2026-12-18）：supervisor 类服务不再随 start 常驻。
                # 闲时由 SUPERVISOR_IDLE_EXIT 空闲自杀退出，首个业务请求由主服务
                # _check_subservice_health 自动拉起（start-<id>）。
                # 回滚：export START_SUPERVISORS=1 恢复旧常驻行为。
                _SUPERVISOR_SVCS=""
                if [ "${START_SUPERVISORS:-0}" != "1" ]; then
                    _SUPERVISOR_SVCS=$("$SCRIPT_DIR/.venv/bin/python" -c "
import yaml
data = yaml.safe_load(open('$SCRIPT_DIR/services/catalog.yaml'))
print(','.join(s['id'] for s in data['services'] if s.get('kind') == 'supervisor'))
" 2>/dev/null)
                fi

                print_step "正在检查 OmniVoice 独立服务..."
                
                if echo ",$_SUPERVISOR_SVCS," | grep -q ",omnivoice,"; then
                        print_info "omnivoice 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_omnivoice_running; then
                    local ov_pid=$(cat "$OMNIVOICE_PID_FILE" 2>/dev/null)
                    print_success "OmniVoice 已在运行 (PID: $ov_pid)"
                else
                    if [ ! -f "$OMNIVOICE_SCRIPT" ]; then
                        print_warn "OmniVoice 服务脚本不存在，跳过"
                        OMNIVOICE_START_OK=0
                    else
                        print_step "正在启动 OmniVoice 独立服务 (端口: $OMNIVOICE_PORT, GPU: $OMNIVOICE_GPU, 预加载: $PRELOAD_OMNIVOICE)..."

                        # 启动前清理：杀掉 PID 文件指向的僵尸进程 + 占用端口的孤儿进程
                        _cleanup_before_start "$OMNIVOICE_PID_FILE" "$OMNIVOICE_PORT" "OmniVoice"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$OMNIVOICE_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$OMNIVOICE_GPU_CANDIDATES" GPU_CANDIDATES="$OMNIVOICE_GPU_CANDIDATES" GPU_ID="$OMNIVOICE_GPU" nohup python "$OMNIVOICE_SCRIPT" >> "$OMNIVOICE_STDOUT_FILE" 2>&1 &
                        local ov_pid=$!
                        echo "$ov_pid" > "$OMNIVOICE_PID_FILE"
                        
                        # 根据预加载设置调整等待时间
                        if [ "$PRELOAD_OMNIVOICE" = "1" ]; then
                            local ov_max_wait=$START_WAIT_PRELOAD  # 预加载需要更长时间
                        else
                            local ov_max_wait=$START_WAIT_NO_PRELOAD  # 不预加载启动更快
                        fi
                        
                        local ov_count=0
                        local ov_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local ov_ready=0
                        while [ $ov_count -lt $ov_max_wait ]; do
                            if kill -0 "$ov_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$OMNIVOICE_PORT/health" >/dev/null 2>&1; then
                                    print_success "OmniVoice 已启动 (PID: $ov_pid, 端口: $OMNIVOICE_PORT)"
                                    ov_ready=1
                                    break
                                fi
                            else
                                print_warn "OmniVoice 启动失败，请检查日志: $OMNIVOICE_LOG_FILE"
                                rm -f "$OMNIVOICE_PID_FILE"
                                break
                            fi
                            sleep 1
                            ov_count=$((ov_count + 1))
                            printf "\r  %s  OmniVoice 启动中... %d/%d 秒" "${ov_spin:$((ov_count % 10)):1}" "$ov_count" "$ov_max_wait"
                        done
                        # 等满超时仍未就绪：进程还活着说明仍在后台启动（多服务并发冷启动时会互相拖慢），
                        # 不判死，提示用户稍后用 status 确认，避免误报失败。
                        if [ "$ov_ready" = "0" ] && kill -0 "$ov_pid" 2>/dev/null; then
                            echo ""
                            print_warn "OmniVoice ${ov_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $OMNIVOICE_LOG_FILE"
                            OMNIVOICE_START_OK=0
                        elif [ "$ov_ready" = "0" ]; then
                            # 进程已退出
                            OMNIVOICE_START_OK=0
                        else
                            OMNIVOICE_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 PilotTTS 独立服务
                echo "----------------------------------------"
                print_step "正在检查 PilotTTS 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",pilottts,"; then
                        print_info "pilottts 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_pilottts_running; then
                    local pt_pid=$(cat "$PILOTTS_PID_FILE" 2>/dev/null)
                    print_success "PilotTTS 已在运行 (PID: $pt_pid)"
                else
                    if [ ! -f "$PILOTTS_SCRIPT" ]; then
                        print_warn "PilotTTS 服务脚本不存在，跳过"
                        PILOTTS_START_OK=0
                    else
                        print_step "正在启动 PilotTTS 独立服务 (端口: $PILOTTS_PORT, GPU: $PILOTTS_GPU, 预加载: $PRELOAD_PILOTTS)..."

                        _cleanup_before_start "$PILOTTS_PID_FILE" "$PILOTTS_PORT" "PilotTTS"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$PILOTTS_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$PILOTTS_GPU_CANDIDATES" GPU_CANDIDATES="$PILOTTS_GPU_CANDIDATES" GPU_ID="$PILOTTS_GPU" nohup python "$PILOTTS_SCRIPT" >> "$PILOTTS_STDOUT_FILE" 2>&1 &
                        local pt_pid=$!
                        echo "$pt_pid" > "$PILOTTS_PID_FILE"

                        if [ "$PRELOAD_PILOTTS" = "1" ]; then
                            local pt_max_wait=$START_WAIT_PRELOAD
                        else
                            local pt_max_wait=$START_WAIT_NO_PRELOAD
                        fi

                        local pt_count=0
                        local pt_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local pt_ready=0
                        while [ $pt_count -lt $pt_max_wait ]; do
                            if kill -0 "$pt_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$PILOTTS_PORT/health" >/dev/null 2>&1; then
                                    print_success "PilotTTS 已启动 (PID: $pt_pid, 端口: $PILOTTS_PORT)"
                                    pt_ready=1
                                    break
                                fi
                            else
                                print_warn "PilotTTS 启动失败，请检查日志: $PILOTTS_LOG_FILE"
                                rm -f "$PILOTTS_PID_FILE"
                                break
                            fi
                            sleep 1
                            pt_count=$((pt_count + 1))
                            printf "\r  %s  PilotTTS 启动中... %d/%d 秒" "${pt_spin:$((pt_count % 10)):1}" "$pt_count" "$pt_max_wait"
                        done
                        # 等满超时仍未就绪：进程还活着说明仍在后台启动，不判死，提示用 status 确认
                        if [ "$pt_ready" = "0" ] && kill -0 "$pt_pid" 2>/dev/null; then
                            echo ""
                            print_warn "PilotTTS ${pt_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $PILOTTS_LOG_FILE"
                            PILOTTS_START_OK=0
                        elif [ "$pt_ready" = "0" ]; then
                            PILOTTS_START_OK=0
                        else
                            PILOTTS_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 GPT-SoVITS 独立服务
                echo "----------------------------------------"
                print_step "正在检查 GPT-SoVITS 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",gptsovits,"; then
                        print_info "gptsovits 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_gptsovits_running; then
                    local gs_pid=$(cat "$GPTSOVITS_PID_FILE" 2>/dev/null)
                    print_success "GPT-SoVITS 已在运行 (PID: $gs_pid)"
                else
                    if [ ! -f "$GPTSOVITS_SCRIPT" ]; then
                        print_warn "GPT-SoVITS 服务脚本不存在，跳过"
                        GPTSOVITS_START_OK=0
                    else
                        print_step "正在启动 GPT-SoVITS 独立服务 (端口: $GPTSOVITS_PORT, GPU: $GPTSOVITS_GPU, 预加载: $PRELOAD_GPTSOVITS)..."

                        _cleanup_before_start "$GPTSOVITS_PID_FILE" "$GPTSOVITS_PORT" "GPT-SoVITS"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$GPTSOVITS_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$GPTSOVITS_GPU_CANDIDATES" GPU_CANDIDATES="$GPTSOVITS_GPU_CANDIDATES" GPU_ID="$GPTSOVITS_GPU" nohup python "$GPTSOVITS_SCRIPT" >> "$GPTSOVITS_STDOUT_FILE" 2>&1 &
                        local gs_pid=$!
                        echo "$gs_pid" > "$GPTSOVITS_PID_FILE"

                        if [ "$PRELOAD_GPTSOVITS" = "1" ]; then
                            local gs_max_wait=$START_WAIT_PRELOAD
                        else
                            local gs_max_wait=$START_WAIT_NO_PRELOAD
                        fi

                        local gs_count=0
                        local gs_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local gs_ready=0
                        while [ $gs_count -lt $gs_max_wait ]; do
                            if kill -0 "$gs_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$GPTSOVITS_PORT/health" >/dev/null 2>&1; then
                                    print_success "GPT-SoVITS 已启动 (PID: $gs_pid, 端口: $GPTSOVITS_PORT)"
                                    gs_ready=1
                                    break
                                fi
                            else
                                print_warn "GPT-SoVITS 启动失败，请检查日志: $GPTSOVITS_LOG_FILE"
                                rm -f "$GPTSOVITS_PID_FILE"
                                break
                            fi
                            sleep 1
                            gs_count=$((gs_count + 1))
                            printf "\r  %s  GPT-SoVITS 启动中... %d/%d 秒" "${gs_spin:$((gs_count % 10)):1}" "$gs_count" "$gs_max_wait"
                        done
                        # 等满超时仍未就绪：进程还活着说明仍在后台启动，不判死，提示用 status 确认
                        if [ "$gs_ready" = "0" ] && kill -0 "$gs_pid" 2>/dev/null; then
                            echo ""
                            print_warn "GPT-SoVITS ${gs_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $GPTSOVITS_LOG_FILE"
                            GPTSOVITS_START_OK=0
                        elif [ "$gs_ready" = "0" ]; then
                            GPTSOVITS_START_OK=0
                        else
                            GPTSOVITS_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 Fish-Speech 独立服务
                echo "----------------------------------------"
                print_step "正在检查 Fish-Speech 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",fishspeech,"; then
                        print_info "fishspeech 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_fishspeech_running; then
                    local fs_pid=$(cat "$FISHSPEECH_PID_FILE" 2>/dev/null)
                    print_success "Fish-Speech 已在运行 (PID: $fs_pid)"
                else
                    if [ ! -f "$FISHSPEECH_SCRIPT" ]; then
                        print_warn "Fish-Speech 服务脚本不存在，跳过"
                        FISHSPEECH_START_OK=0
                    else
                        print_step "正在启动 Fish-Speech 独立服务 (端口: $FISHSPEECH_PORT, GPU: $FISHSPEECH_GPU, 预加载: $PRELOAD_FISHSPEECH)..."

                        _cleanup_before_start "$FISHSPEECH_PID_FILE" "$FISHSPEECH_PORT" "Fish-Speech"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$FISHSPEECH_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$FISHSPEECH_GPU_CANDIDATES" GPU_CANDIDATES="$FISHSPEECH_GPU_CANDIDATES" GPU_ID="$FISHSPEECH_GPU" FISHSPEECH_MAX_SEQ_LEN="$FISHSPEECH_MAX_SEQ_LEN" nohup python "$FISHSPEECH_SCRIPT" >> "$FISHSPEECH_STDOUT_FILE" 2>&1 &
                        local fs_pid=$!
                        echo "$fs_pid" > "$FISHSPEECH_PID_FILE"

                        if [ "$PRELOAD_FISHSPEECH" = "1" ]; then
                            local fs_max_wait=$START_WAIT_PRELOAD
                        else
                            local fs_max_wait=$START_WAIT_NO_PRELOAD
                        fi

                        local fs_count=0
                        local fs_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local fs_ready=0
                        while [ $fs_count -lt $fs_max_wait ]; do
                            if kill -0 "$fs_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$FISHSPEECH_PORT/health" >/dev/null 2>&1; then
                                    print_success "Fish-Speech 已启动 (PID: $fs_pid, 端口: $FISHSPEECH_PORT)"
                                    fs_ready=1
                                    break
                                fi
                            else
                                print_warn "Fish-Speech 启动失败，请检查日志: $FISHSPEECH_LOG_FILE"
                                rm -f "$FISHSPEECH_PID_FILE"
                                break
                            fi
                            sleep 1
                            fs_count=$((fs_count + 1))
                            printf "\r  %s  Fish-Speech 启动中... %d/%d 秒" "${fs_spin:$((fs_count % 10)):1}" "$fs_count" "$fs_max_wait"
                        done
                        if [ "$fs_ready" = "0" ] && kill -0 "$fs_pid" 2>/dev/null; then
                            echo ""
                            print_warn "Fish-Speech ${fs_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $FISHSPEECH_LOG_FILE"
                            FISHSPEECH_START_OK=0
                        elif [ "$fs_ready" = "0" ]; then
                            FISHSPEECH_START_OK=0
                        else
                            FISHSPEECH_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 CosyVoice 独立服务
                echo "----------------------------------------"
                print_step "正在检查 CosyVoice 独立服务..."

                if echo ",$_RETIRED_SVC," | grep -q ",cosyvoice,"; then
                                                print_info "cosyvoice 已下架（catalog: retired），跳过启动"
                        COSYVOICE_START_OK=0   # 已下架不计入"全部启动成功"
                    elif is_cosyvoice_running; then
                    local cv_pid=$(cat "$COSYVOICE_PID_FILE" 2>/dev/null)
                    print_success "CosyVoice 已在运行 (PID: $cv_pid)"
                else
                    if [ ! -f "$COSYVOICE_SCRIPT" ]; then
                        print_warn "CosyVoice 服务脚本不存在，跳过"
                        COSYVOICE_START_OK=0
                    else
                        print_step "正在启动 CosyVoice 独立服务 (端口: $COSYVOICE_PORT, GPU: $COSYVOICE_GPU, 预加载: $PRELOAD_COSYVOICE)..."

                        _cleanup_before_start "$COSYVOICE_PID_FILE" "$COSYVOICE_PORT" "CosyVoice"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$COSYVOICE_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$COSYVOICE_GPU_CANDIDATES" GPU_CANDIDATES="$COSYVOICE_GPU_CANDIDATES" GPU_ID="$COSYVOICE_GPU" nohup python "$COSYVOICE_SCRIPT" >> "$COSYVOICE_STDOUT_FILE" 2>&1 &
                        local cv_pid=$!
                        echo "$cv_pid" > "$COSYVOICE_PID_FILE"

                        # 根据预加载设置调整等待时间
                        if [ "$PRELOAD_COSYVOICE" = "1" ]; then
                            local cv_max_wait=$START_WAIT_PRELOAD  # 预加载需要更长时间
                        else
                            local cv_max_wait=$START_WAIT_NO_PRELOAD   # 不预加载启动更快
                        fi

                        local cv_count=0
                        local cv_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local cv_ready=0
                        while [ $cv_count -lt $cv_max_wait ]; do
                            if kill -0 "$cv_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$COSYVOICE_PORT/health" >/dev/null 2>&1; then
                                    print_success "CosyVoice 已启动 (PID: $cv_pid, 端口: $COSYVOICE_PORT)"
                                    cv_ready=1
                                    break
                                fi
                            else
                                print_warn "CosyVoice 启动失败，请检查日志: $COSYVOICE_LOG_FILE"
                                rm -f "$COSYVOICE_PID_FILE"
                                break
                            fi
                            sleep 1
                            cv_count=$((cv_count + 1))
                            printf "\r  %s  CosyVoice 启动中... %d/%d 秒" "${cv_spin:$((cv_count % 10)):1}" "$cv_count" "$cv_max_wait"
                        done
                        # 等满超时仍未就绪：进程还活着说明仍在后台启动（多服务并发冷启动时会互相拖慢），
                        # 不判死，提示用户稍后用 status 确认，避免误报失败。
                        if [ "$cv_ready" = "0" ] && kill -0 "$cv_pid" 2>/dev/null; then
                            echo ""
                            print_warn "CosyVoice ${cv_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $COSYVOICE_LOG_FILE"
                            COSYVOICE_START_OK=0
                        elif [ "$cv_ready" = "0" ]; then
                            # 进程已退出
                            COSYVOICE_START_OK=0
                        else
                            COSYVOICE_START_OK=1
                        fi
                    fi
                fi


                # 自动启动 VoxCPM 独立服务
                echo "----------------------------------------"
                print_step "正在检查 VoxCPM 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",voxcpm,"; then
                        print_info "voxcpm 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_voxcpm_running; then
                    local vc_pid=$(cat "$VOXCPM_PID_FILE" 2>/dev/null)
                    print_success "VoxCPM 已在运行 (PID: ${vc_pid})"
                    VOXCPM_START_OK=1
                else
                    if [ ! -f "$VOXCPM_SCRIPT" ]; then
                        print_warn "VoxCPM 服务脚本不存在，跳过"
                        VOXCPM_START_OK=0
                    else
                        print_step "正在启动 VoxCPM 独立服务 (端口: $VOXCPM_PORT, GPU: $VOXCPM_GPU, 预加载: $PRELOAD_VOXCPM)..."

                        _cleanup_before_start "$VOXCPM_PID_FILE" "$VOXCPM_PORT" "VoxCPM"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$VOXCPM_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$VOXCPM_GPU_CANDIDATES" GPU_CANDIDATES="$VOXCPM_GPU_CANDIDATES" GPU_ID="$VOXCPM_GPU" nohup python "$VOXCPM_SCRIPT" >> "$VOXCPM_STDOUT_FILE" 2>&1 &
                        local vc_pid=$!
                        echo "$vc_pid" > "$VOXCPM_PID_FILE"

                        # 根据预加载设置调整等待时间
                        if [ "$PRELOAD_VOXCPM" = "1" ]; then
                            local vc_max_wait=$START_WAIT_PRELOAD  # 预加载需要更长时间
                        else
                            local vc_max_wait=$START_WAIT_NO_PRELOAD   # 不预加载启动更快
                        fi

                        local vc_count=0
                        local vc_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local vc_ready=0
                        while [ $vc_count -lt $vc_max_wait ]; do
                            if kill -0 "$vc_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$VOXCPM_PORT/health" >/dev/null 2>&1; then
                                    print_success "VoxCPM 已启动 (PID: ${vc_pid}, 端口: $VOXCPM_PORT)"
                                    vc_ready=1
                                    break
                                fi
                            else
                                print_warn "VoxCPM 启动失败，请检查日志: $VOXCPM_LOG_FILE"
                                rm -f "$VOXCPM_PID_FILE"
                                break
                            fi
                            sleep 1
                            vc_count=$(( vc_count + 1 ))
                            printf "\r  %s  VoxCPM 启动中... %d/%d 秒" "${vc_spin:$(( vc_count % 10)):1}" "$vc_count" "$vc_max_wait"
                        done
                        if [ "$vc_ready" = "0" ] && kill -0 "$vc_pid" 2>/dev/null; then
                            echo ""
                            print_warn "VoxCPM 未在超时内就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $VOXCPM_LOG_FILE"
                            VOXCPM_START_OK=0
                        elif [ "$vc_ready" = "0" ]; then
                            VOXCPM_START_OK=0
                        else
                            VOXCPM_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 dots.tts 独立服务
                echo "----------------------------------------"
                print_step "正在检查 dots.tts 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",dotstts,"; then
                        print_info "dotstts 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_dotstts_running; then
                    local dt_pid=$(cat "$DOTSTTS_PID_FILE" 2>/dev/null)
                    print_success "dots.tts 已在运行 (PID: ${dt_pid})"
                    DOTSTTS_START_OK=1
                else
                    if [ ! -f "$DOTSTTS_SCRIPT" ]; then
                        print_warn "dots.tts 服务脚本不存在，跳过"
                        DOTSTTS_START_OK=0
                    else
                        print_step "正在启动 dots.tts 独立服务 (端口: $DOTSTTS_PORT, GPU: $DOTSTTS_GPU, 预加载: $PRELOAD_DOTSTTS)..."

                        _cleanup_before_start "$DOTSTTS_PID_FILE" "$DOTSTTS_PORT" "dots.tts"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$DOTSTTS_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$DOTSTTS_GPU_CANDIDATES" GPU_CANDIDATES="$DOTSTTS_GPU_CANDIDATES" GPU_ID="$DOTSTTS_GPU" nohup python "$DOTSTTS_SCRIPT" >> "$DOTSTTS_STDOUT_FILE" 2>&1 &
                        local dt_pid=$!
                        echo "$dt_pid" > "$DOTSTTS_PID_FILE"

                        # 根据预加载设置调整等待时间
                        if [ "$PRELOAD_DOTSTTS" = "1" ]; then
                            local dt_max_wait=$START_WAIT_PRELOAD  # 预加载需要更长时间
                        else
                            local dt_max_wait=$START_WAIT_NO_PRELOAD   # 不预加载启动更快
                        fi

                        local dt_count=0
                        local dt_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local dt_ready=0
                        while [ $dt_count -lt $dt_max_wait ]; do
                            if kill -0 "$dt_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$DOTSTTS_PORT/health" >/dev/null 2>&1; then
                                    print_success "dots.tts 已启动 (PID: ${dt_pid}, 端口: $DOTSTTS_PORT)"
                                    dt_ready=1
                                    break
                                fi
                            else
                                print_warn "dots.tts 启动失败，请检查日志: $DOTSTTS_LOG_FILE"
                                rm -f "$DOTSTTS_PID_FILE"
                                break
                            fi
                            sleep 1
                            dt_count=$(( dt_count + 1 ))
                            printf "\r  %s  dots.tts 启动中... %d/%d 秒" "${dt_spin:$(( dt_count % 10)):1}" "$dt_count" "$dt_max_wait"
                        done
                        if [ "$dt_ready" = "0" ] && kill -0 "$dt_pid" 2>/dev/null; then
                            echo ""
                            print_warn "dots.tts 未在超时内就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $DOTSTTS_LOG_FILE"
                            DOTSTTS_START_OK=0
                        elif [ "$dt_ready" = "0" ]; then
                            DOTSTTS_START_OK=0
                        else
                            DOTSTTS_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 Qwen3-TTS 独立服务
                echo "----------------------------------------"
                print_step "正在检查 Qwen3-TTS 独立服务..."

                if echo ",$_RETIRED_SVC," | grep -q ",qwen3tts,"; then
                                                print_info "qwen3tts 已下架（catalog: retired），跳过启动"
                        QWEN3TTS_START_OK=0   # 已下架不计入"全部启动成功"
                    elif is_qwen3tts_running; then
                    local q3_pid=$(cat "$QWEN3TTS_PID_FILE" 2>/dev/null)
                    print_success "Qwen3-TTS 已在运行 (PID: ${q3_pid})"
                    QWEN3TTS_START_OK=1
                else
                    if [ ! -f "$QWEN3TTS_SCRIPT" ]; then
                        print_warn "Qwen3-TTS 服务脚本不存在，跳过"
                        QWEN3TTS_START_OK=0
                    else
                        print_step "正在启动 Qwen3-TTS 独立服务 (端口: $QWEN3TTS_PORT, GPU: $QWEN3TTS_GPU, 预加载: $PRELOAD_QWEN3TTS)..."

                        _cleanup_before_start "$QWEN3TTS_PID_FILE" "$QWEN3TTS_PORT" "Qwen3-TTS"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$QWEN3TTS_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$QWEN3TTS_GPU_CANDIDATES" GPU_CANDIDATES="$QWEN3TTS_GPU_CANDIDATES" GPU_ID="$QWEN3TTS_GPU" nohup python "$QWEN3TTS_SCRIPT" >> "$QWEN3TTS_STDOUT_FILE" 2>&1 &
                        local q3_pid=$!
                        echo "$q3_pid" > "$QWEN3TTS_PID_FILE"

                        # 根据预加载设置调整等待时间
                        if [ "$PRELOAD_QWEN3TTS" = "1" ]; then
                            local q3_max_wait=$START_WAIT_PRELOAD  # 预加载需要更长时间
                        else
                            local q3_max_wait=$START_WAIT_NO_PRELOAD   # 不预加载启动更快
                        fi

                        local q3_count=0
                        local q3_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local q3_ready=0
                        while [ $q3_count -lt $q3_max_wait ]; do
                            if kill -0 "$q3_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$QWEN3TTS_PORT/health" >/dev/null 2>&1; then
                                    print_success "Qwen3-TTS 已启动 (PID: ${q3_pid}, 端口: $QWEN3TTS_PORT)"
                                    q3_ready=1
                                    break
                                fi
                            else
                                print_warn "Qwen3-TTS 启动失败，请检查日志: $QWEN3TTS_LOG_FILE"
                                rm -f "$QWEN3TTS_PID_FILE"
                                break
                            fi
                            sleep 1
                            q3_count=$(( q3_count + 1 ))
                            printf "\r  %s  Qwen3-TTS 启动中... %d/%d 秒" "${q3_spin:$(( q3_count % 10)):1}" "$q3_count" "$q3_max_wait"
                        done
                        if [ "$q3_ready" = "0" ] && kill -0 "$q3_pid" 2>/dev/null; then
                            echo ""
                            print_warn "Qwen3-TTS 未在超时内就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $QWEN3TTS_LOG_FILE"
                            QWEN3TTS_START_OK=0
                        elif [ "$q3_ready" = "0" ]; then
                            QWEN3TTS_START_OK=0
                        else
                            QWEN3TTS_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 IndexTTS 独立服务
                echo "----------------------------------------"
                print_step "正在检查 IndexTTS 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",indextts,"; then
                        print_info "indextts 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_indextts_running; then
                    local ix_pid=$(cat "$INDEXTTS_PID_FILE" 2>/dev/null)
                    print_success "IndexTTS 已在运行 (PID: ${ix_pid})"
                    INDEXTTS_START_OK=1
                else
                    if [ ! -f "$INDEXTTS_SCRIPT" ]; then
                        print_warn "IndexTTS 服务脚本不存在，跳过"
                        INDEXTTS_START_OK=0
                    else
                        print_step "正在启动 IndexTTS 独立服务 (端口: $INDEXTTS_PORT, GPU: $INDEXTTS_GPU, 预加载: $PRELOAD_INDEXTTS)..."

                        _cleanup_before_start "$INDEXTTS_PID_FILE" "$INDEXTTS_PORT" "IndexTTS"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$INDEXTTS_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$INDEXTTS_GPU_CANDIDATES" GPU_CANDIDATES="$INDEXTTS_GPU_CANDIDATES" GPU_ID="$INDEXTTS_GPU" nohup python "$INDEXTTS_SCRIPT" >> "$INDEXTTS_STDOUT_FILE" 2>&1 &
                        local ix_pid=$!
                        echo "$ix_pid" > "$INDEXTTS_PID_FILE"

                        # 根据预加载设置调整等待时间
                        if [ "$PRELOAD_INDEXTTS" = "1" ]; then
                            local ix_max_wait=$START_WAIT_PRELOAD  # 预加载需要更长时间
                        else
                            local ix_max_wait=$START_WAIT_NO_PRELOAD   # 不预加载启动更快
                        fi

                        local ix_count=0
                        local ix_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local ix_ready=0
                        while [ $ix_count -lt $ix_max_wait ]; do
                            if kill -0 "$ix_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$INDEXTTS_PORT/health" >/dev/null 2>&1; then
                                    print_success "IndexTTS 已启动 (PID: ${ix_pid}, 端口: $INDEXTTS_PORT)"
                                    ix_ready=1
                                    break
                                fi
                            else
                                print_warn "IndexTTS 启动失败，请检查日志: $INDEXTTS_LOG_FILE"
                                rm -f "$INDEXTTS_PID_FILE"
                                break
                            fi
                            sleep 1
                            ix_count=$(( ix_count + 1 ))
                            printf "\r  %s  IndexTTS 启动中... %d/%d 秒" "${ix_spin:$(( ix_count % 10)):1}" "$ix_count" "$ix_max_wait"
                        done
                        if [ "$ix_ready" = "0" ] && kill -0 "$ix_pid" 2>/dev/null; then
                            echo ""
                            print_warn "IndexTTS 未在超时内就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $INDEXTTS_LOG_FILE"
                            INDEXTTS_START_OK=0
                        elif [ "$ix_ready" = "0" ]; then
                            INDEXTTS_START_OK=0
                        else
                            INDEXTTS_START_OK=1
                        fi
                    fi
                fi
                # 自动启动 FireRedTTS3 独立服务
                echo "----------------------------------------"
                print_step "正在检查 FireRedTTS3 独立服务..."

                if echo ",$_RETIRED_SVC," | grep -q ",fireredtts3,"; then
                                                print_info "fireredtts3 已下架（catalog: retired），跳过启动"
                        FIREREDTTS3_START_OK=0   # 已下架不计入"全部启动成功"
                    elif is_fireredtts3_running; then
                    local fr3_pid=$(cat "$FIREREDTTS3_PID_FILE" 2>/dev/null)
                    print_success "FireRedTTS3 已在运行 (PID: $fr3_pid)"
                    FIREREDTTS3_START_OK=1
                else
                    if [ ! -f "$FIREREDTTS3_SCRIPT" ]; then
                        print_warn "FireRedTTS3 服务脚本不存在，跳过"
                        FIREREDTTS3_START_OK=0
                    else
                        print_step "正在启动 FireRedTTS3 独立服务 (端口: $FIREREDTTS3_PORT, GPU: $FIREREDTTS3_GPU, 预加载: $PRELOAD_FIREREDTTS3)..."

                        _cleanup_before_start "$FIREREDTTS3_PID_FILE" "$FIREREDTTS3_PORT" "FireRedTTS3"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$FIREREDTTS3_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$FIREREDTTS3_GPU_CANDIDATES" GPU_CANDIDATES="$FIREREDTTS3_GPU_CANDIDATES" GPU_ID="$FIREREDTTS3_GPU" nohup python "$FIREREDTTS3_SCRIPT" >> "$FIREREDTTS3_STDOUT_FILE" 2>&1 &
                        local fr3_pid=$!
                        echo "$fr3_pid" > "$FIREREDTTS3_PID_FILE"

                        if [ "$PRELOAD_FIREREDTTS3" = "1" ]; then
                            local fr3_max_wait=$START_WAIT_PRELOAD
                        else
                            local fr3_max_wait=$START_WAIT_NO_PRELOAD
                        fi

                        local fr3_count=0
                        local fr3_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local fr3_ready=0
                        while [ $fr3_count -lt $fr3_max_wait ]; do
                            if kill -0 "$fr3_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$FIREREDTTS3_PORT/health" >/dev/null 2>&1; then
                                    print_success "FireRedTTS3 已启动 (PID: $fr3_pid, 端口: $FIREREDTTS3_PORT)"
                                    fr3_ready=1
                                    break
                                fi
                            else
                                print_warn "FireRedTTS3 启动失败，请检查日志: $FIREREDTTS3_LOG_FILE"
                                rm -f "$FIREREDTTS3_PID_FILE"
                                break
                            fi
                            sleep 1
                            fr3_count=$((fr3_count + 1))
                            printf "\r  %s  FireRedTTS3 启动中... %d/%d 秒" "${fr3_spin:$((fr3_count % 10)):1}" "$fr3_count" "$fr3_max_wait"
                        done
                        if [ "$fr3_ready" = "0" ] && kill -0 "$fr3_pid" 2>/dev/null; then
                            echo ""
                            print_warn "FireRedTTS3 ${fr3_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $FIREREDTTS3_LOG_FILE"
                            FIREREDTTS3_START_OK=0
                        elif [ "$fr3_ready" = "0" ]; then
                            FIREREDTTS3_START_OK=0
                        else
                            FIREREDTTS3_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 Seed-VC 独立服务（音声转换）
                echo "----------------------------------------"
                print_step "正在检查 Seed-VC 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",seedvc,"; then
                        print_info "seedvc 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_seedvc_running; then
                    local svc_pid=$(cat "$SEEDVC_PID_FILE" 2>/dev/null)
                    print_success "Seed-VC 已在运行 (PID: $svc_pid)"
                    SEEDVC_START_OK=1
                else
                    if [ ! -f "$SEEDVC_SCRIPT" ]; then
                        print_warn "Seed-VC 服务脚本不存在，跳过"
                        SEEDVC_START_OK=0
                    else
                        print_step "正在启动 Seed-VC 独立服务 (端口: $SEEDVC_PORT, GPU: $SEEDVC_GPU)..."

                        _cleanup_before_start "$SEEDVC_PID_FILE" "$SEEDVC_PORT" "Seed-VC"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$SEEDVC_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$SEEDVC_GPU_CANDIDATES" GPU_CANDIDATES="$SEEDVC_GPU_CANDIDATES" GPU_ID="$SEEDVC_GPU" nohup python "$SEEDVC_SCRIPT" >> "$SEEDVC_STDOUT_FILE" 2>&1 &
                        local svc_pid=$!
                        echo "$svc_pid" > "$SEEDVC_PID_FILE"

                        # 懒加载：导入 + uvicorn 启动即就绪
                        local svc_max_wait=$START_WAIT_NO_PRELOAD
                        local svc_count=0
                        local svc_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local svc_ready=0
                        while [ $svc_count -lt $svc_max_wait ]; do
                            if kill -0 "$svc_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$SEEDVC_PORT/health" >/dev/null 2>&1; then
                                    print_success "Seed-VC 已启动 (PID: $svc_pid, 端口: $SEEDVC_PORT)"
                                    svc_ready=1
                                    break
                                fi
                            else
                                print_warn "Seed-VC 启动失败，请检查日志: $SEEDVC_LOG_FILE"
                                rm -f "$SEEDVC_PID_FILE"
                                break
                            fi
                            sleep 1
                            svc_count=$((svc_count + 1))
                            printf "\r  %s  Seed-VC 启动中... %d/%d 秒" "${svc_spin:$((svc_count % 10)):1}" "$svc_count" "$svc_max_wait"
                        done
                        if [ "$svc_ready" = "0" ] && kill -0 "$svc_pid" 2>/dev/null; then
                            echo ""
                            print_warn "Seed-VC ${svc_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $SEEDVC_LOG_FILE"
                            SEEDVC_START_OK=0
                        elif [ "$svc_ready" = "0" ]; then
                            SEEDVC_START_OK=0
                        else
                            SEEDVC_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 MeanVC 独立服务（音声转换）
                echo "----------------------------------------"
                print_step "正在检查 MeanVC 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",meanvc,"; then
                        print_info "meanvc 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_meanvc_running; then
                    local svc_pid=$(cat "$MEANVC_PID_FILE" 2>/dev/null)
                    print_success "MeanVC 已在运行 (PID: $svc_pid)"
                    MEANVC_START_OK=1
                else
                    if [ ! -f "$MEANVC_SCRIPT" ]; then
                        print_warn "MeanVC 服务脚本不存在，跳过"
                        MEANVC_START_OK=0
                    else
                        print_step "正在启动 MeanVC 独立服务 (端口: $MEANVC_PORT, GPU: $MEANVC_GPU)..."

                        _cleanup_before_start "$MEANVC_PID_FILE" "$MEANVC_PORT" "MeanVC"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$MEANVC_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$MEANVC_GPU_CANDIDATES" GPU_CANDIDATES="$MEANVC_GPU_CANDIDATES" GPU_ID="$MEANVC_GPU" nohup python "$MEANVC_SCRIPT" >> "$MEANVC_STDOUT_FILE" 2>&1 &
                        local svc_pid=$!
                        echo "$svc_pid" > "$MEANVC_PID_FILE"

                        # 懒加载：导入 + uvicorn 启动即就绪
                        local svc_max_wait=$START_WAIT_NO_PRELOAD
                        local svc_count=0
                        local svc_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local svc_ready=0
                        while [ $svc_count -lt $svc_max_wait ]; do
                            if kill -0 "$svc_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$MEANVC_PORT/health" >/dev/null 2>&1; then
                                    print_success "MeanVC 已启动 (PID: $svc_pid, 端口: $MEANVC_PORT)"
                                    svc_ready=1
                                    break
                                fi
                            else
                                print_warn "MeanVC 启动失败，请检查日志: $MEANVC_LOG_FILE"
                                rm -f "$MEANVC_PID_FILE"
                                break
                            fi
                            sleep 1
                            svc_count=$((svc_count + 1))
                            printf "\r  %s  MeanVC 启动中... %d/%d 秒" "${svc_spin:$((svc_count % 10)):1}" "$svc_count" "$svc_max_wait"
                        done
                        if [ "$svc_ready" = "0" ] && kill -0 "$svc_pid" 2>/dev/null; then
                            echo ""
                            print_warn "MeanVC ${svc_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $MEANVC_LOG_FILE"
                            MEANVC_START_OK=0
                        elif [ "$svc_ready" = "0" ]; then
                            MEANVC_START_OK=0
                        else
                            MEANVC_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 Vevo 独立服务（音声转换）
                echo "----------------------------------------"
                print_step "正在检查 Vevo 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",vevo,"; then
                        print_info "vevo 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_vevo_running; then
                    local svc_pid=$(cat "$VEVO_PID_FILE" 2>/dev/null)
                    print_success "Vevo 已在运行 (PID: $svc_pid)"
                    VEVO_START_OK=1
                else
                    if [ ! -f "$VEVO_SCRIPT" ]; then
                        print_warn "Vevo 服务脚本不存在，跳过"
                        VEVO_START_OK=0
                    else
                        print_step "正在启动 Vevo 独立服务 (端口: $VEVO_PORT, GPU: $VEVO_GPU)..."

                        _cleanup_before_start "$VEVO_PID_FILE" "$VEVO_PORT" "Vevo"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$VEVO_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$VEVO_GPU_CANDIDATES" GPU_CANDIDATES="$VEVO_GPU_CANDIDATES" GPU_ID="$VEVO_GPU" nohup python "$VEVO_SCRIPT" >> "$VEVO_STDOUT_FILE" 2>&1 &
                        local svc_pid=$!
                        echo "$svc_pid" > "$VEVO_PID_FILE"

                        # 懒加载：导入 + uvicorn 启动即就绪
                        local svc_max_wait=$START_WAIT_NO_PRELOAD
                        local svc_count=0
                        local svc_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local svc_ready=0
                        while [ $svc_count -lt $svc_max_wait ]; do
                            if kill -0 "$svc_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$VEVO_PORT/health" >/dev/null 2>&1; then
                                    print_success "Vevo 已启动 (PID: $svc_pid, 端口: $VEVO_PORT)"
                                    svc_ready=1
                                    break
                                fi
                            else
                                print_warn "Vevo 启动失败，请检查日志: $VEVO_LOG_FILE"
                                rm -f "$VEVO_PID_FILE"
                                break
                            fi
                            sleep 1
                            svc_count=$((svc_count + 1))
                            printf "\r  %s  Vevo 启动中... %d/%d 秒" "${svc_spin:$((svc_count % 10)):1}" "$svc_count" "$svc_max_wait"
                        done
                        if [ "$svc_ready" = "0" ] && kill -0 "$svc_pid" 2>/dev/null; then
                            echo ""
                            print_warn "Vevo ${svc_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $VEVO_LOG_FILE"
                            VEVO_START_OK=0
                        elif [ "$svc_ready" = "0" ]; then
                            VEVO_START_OK=0
                        else
                            VEVO_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 so-vits-svc 独立服务（歌声转换+训练）
                echo "----------------------------------------"
                print_step "正在检查 so-vits-svc 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",sovits,"; then
                        print_info "sovits 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_sovits_running; then
                    local svc_pid=$(cat "$SOVITS_PID_FILE" 2>/dev/null)
                    print_success "so-vits-svc 已在运行 (PID: $svc_pid)"
                    SOVITS_START_OK=1
                else
                    if [ ! -f "$SOVITS_SCRIPT" ]; then
                        print_warn "so-vits-svc 服务脚本不存在，跳过"
                        SOVITS_START_OK=0
                    else
                        print_step "正在启动 so-vits-svc 独立服务 (端口: $SOVITS_PORT, GPU: $SOVITS_GPU)..."

                        _cleanup_before_start "$SOVITS_PID_FILE" "$SOVITS_PORT" "so-vits-svc"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$SOVITS_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$SOVITS_GPU_CANDIDATES" GPU_CANDIDATES="$SOVITS_GPU_CANDIDATES" GPU_ID="$SOVITS_GPU" nohup python "$SOVITS_SCRIPT" >> "$SOVITS_STDOUT_FILE" 2>&1 &
                        local svc_pid=$!
                        echo "$svc_pid" > "$SOVITS_PID_FILE"

                        # 懒加载：导入 + uvicorn 启动即就绪
                        local svc_max_wait=$START_WAIT_NO_PRELOAD
                        local svc_count=0
                        local svc_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local svc_ready=0
                        while [ $svc_count -lt $svc_max_wait ]; do
                            if kill -0 "$svc_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$SOVITS_PORT/health" >/dev/null 2>&1; then
                                    print_success "so-vits-svc 已启动 (PID: $svc_pid, 端口: $SOVITS_PORT)"
                                    svc_ready=1
                                    break
                                fi
                            else
                                print_warn "so-vits-svc 启动失败，请检查日志: $SOVITS_LOG_FILE"
                                rm -f "$SOVITS_PID_FILE"
                                break
                            fi
                            sleep 1
                            svc_count=$((svc_count + 1))
                            printf "\r  %s  so-vits-svc 启动中... %d/%d 秒" "${svc_spin:$((svc_count % 10)):1}" "$svc_count" "$svc_max_wait"
                        done
                        if [ "$svc_ready" = "0" ] && kill -0 "$svc_pid" 2>/dev/null; then
                            echo ""
                            print_warn "so-vits-svc ${svc_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $SOVITS_LOG_FILE"
                            SOVITS_START_OK=0
                        elif [ "$svc_ready" = "0" ]; then
                            SOVITS_START_OK=0
                        else
                            SOVITS_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 AuK 独立服务（语音生成+编辑）
                echo "----------------------------------------"
                print_step "正在检查 AuK 独立服务..."

                if echo ",$_RETIRED_SVC," | grep -q ",auk,"; then
                                                print_info "auk 已下架（catalog: retired），跳过启动"
                        AUK_START_OK=0   # 已下架不计入"全部启动成功"
                    elif is_auk_running; then
                    local svc_pid=$(cat "$AUK_PID_FILE" 2>/dev/null)
                    print_success "AuK 已在运行 (PID: $svc_pid)"
                    AUK_START_OK=1
                else
                    if [ ! -f "$AUK_SCRIPT" ]; then
                        print_warn "AuK 服务脚本不存在，跳过"
                        AUK_START_OK=0
                    else
                        print_step "正在启动 AuK 独立服务 (端口: $AUK_PORT, GPU: $AUK_GPU)..."

                        _cleanup_before_start "$AUK_PID_FILE" "$AUK_PORT" "AuK"

                        cd "$SCRIPT_DIR"
                        rotate_stdout_log "$AUK_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$AUK_GPU_CANDIDATES" GPU_CANDIDATES="$AUK_GPU_CANDIDATES" GPU_ID="$AUK_GPU" nohup python "$AUK_SCRIPT" >> "$AUK_STDOUT_FILE" 2>&1 &
                        local svc_pid=$!
                        echo "$svc_pid" > "$AUK_PID_FILE"

                        # 懒加载：导入 + uvicorn 启动即就绪
                        local svc_max_wait=$START_WAIT_NO_PRELOAD
                        local svc_count=0
                        local svc_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local svc_ready=0
                        while [ $svc_count -lt $svc_max_wait ]; do
                            if kill -0 "$svc_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$AUK_PORT/health" >/dev/null 2>&1; then
                                    print_success "AuK 已启动 (PID: $svc_pid, 端口: $AUK_PORT)"
                                    svc_ready=1
                                    break
                                fi
                            else
                                print_warn "AuK 启动失败，请检查日志: $AUK_LOG_FILE"
                                rm -f "$AUK_PID_FILE"
                                break
                            fi
                            sleep 1
                            svc_count=$((svc_count + 1))
                            printf "\r  %s  AuK 启动中... %d/%d 秒" "${svc_spin:$((svc_count % 10)):1}" "$svc_count" "$svc_max_wait"
                        done
                        if [ "$svc_ready" = "0" ] && kill -0 "$svc_pid" 2>/dev/null; then
                            echo ""
                            print_warn "AuK ${svc_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $AUK_LOG_FILE"
                            AUK_START_OK=0
                        elif [ "$svc_ready" = "0" ]; then
                            AUK_START_OK=0
                        else
                            AUK_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 YuE2 独立服务（歌曲生成）
                echo "----------------------------------------"
                print_step "正在检查 YuE2 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",yue,"; then
                        print_info "yue 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_yue_running; then
                    local yue_pid=$(cat "$YUE_PID_FILE" 2>/dev/null)
                    print_success "YuE2 已在运行 (PID: $yue_pid)"
                    YUE_START_OK=1
                else
                    if [ ! -f "$YUE_SCRIPT" ]; then
                        print_warn "YuE2 服务脚本不存在，跳过"
                        YUE_START_OK=0
                    else
                        print_step "正在启动 YuE2 独立服务 (端口: $YUE_PORT, GPU: $YUE_GPU)..."

                        _cleanup_before_start "$YUE_PID_FILE" "$YUE_PORT" "YuE2"

                        cd "$SCRIPT_DIR"
                        # 独立 venv（Python 3.12 + torch 2.10），不经主 .venv
                        rotate_stdout_log "$YUE_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$YUE_GPU_CANDIDATES" GPU_CANDIDATES="$YUE_GPU_CANDIDATES" GPU_ID="$YUE_GPU" nohup "$YUE_VENV/bin/python" "$YUE_SCRIPT" >> "$YUE_STDOUT_FILE" 2>&1 &
                        local yue_pid=$!
                        echo "$yue_pid" > "$YUE_PID_FILE"

                        # 懒加载：导入 + uvicorn 启动即就绪
                        local yue_max_wait=$START_WAIT_NO_PRELOAD
                        local yue_count=0
                        local yue_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local yue_ready=0
                        while [ $yue_count -lt $yue_max_wait ]; do
                            if kill -0 "$yue_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$YUE_PORT/health" >/dev/null 2>&1; then
                                    print_success "YuE2 已启动 (PID: $yue_pid, 端口: $YUE_PORT)"
                                    yue_ready=1
                                    break
                                fi
                            else
                                print_warn "YuE2 启动失败，请检查日志: $YUE_LOG_FILE"
                                rm -f "$YUE_PID_FILE"
                                break
                            fi
                            sleep 1
                            yue_count=$((yue_count + 1))
                            printf "\r  %s  YuE2 启动中... %d/%d 秒" "${yue_spin:$((yue_count % 10)):1}" "$yue_count" "$yue_max_wait"
                        done
                        if [ "$yue_ready" = "0" ] && kill -0 "$yue_pid" 2>/dev/null; then
                            echo ""
                            print_warn "YuE2 ${yue_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $YUE_LOG_FILE"
                            YUE_START_OK=0
                        elif [ "$yue_ready" = "0" ]; then
                            YUE_START_OK=0
                        else
                            YUE_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 Dasheng-AudioGen 独立服务（场景音频生成）
                echo "----------------------------------------"
                print_step "正在检查 Dasheng-AudioGen 独立服务..."

                if echo ",$_SUPERVISOR_SVCS," | grep -q ",dasheng,"; then
                        print_info "dasheng 按需模式：不随 start 常驻（首个请求自动拉起）"
                    elif is_dasheng_running; then
                    local dasheng_pid=$(cat "$DASHENG_PID_FILE" 2>/dev/null)
                    print_success "Dasheng-AudioGen 已在运行 (PID: $dasheng_pid)"
                    DASHENG_START_OK=1
                else
                    if [ ! -f "$DASHENG_SCRIPT" ]; then
                        print_warn "Dasheng 服务脚本不存在，跳过"
                        DASHENG_START_OK=0
                    else
                        print_step "正在启动 Dasheng-AudioGen 独立服务 (端口: $DASHENG_PORT, GPU: $DASHENG_GPU)..."

                        _cleanup_before_start "$DASHENG_PID_FILE" "$DASHENG_PORT" "Dasheng"

                        cd "$SCRIPT_DIR"
                        # 主 .venv（transformers 4.57 + torch 2.8 兼容），不经独立 venv
                        rotate_stdout_log "$DASHENG_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$DASHENG_GPU_CANDIDATES" GPU_CANDIDATES="$DASHENG_GPU_CANDIDATES" GPU_ID="$DASHENG_GPU" nohup python "$DASHENG_SCRIPT" >> "$DASHENG_STDOUT_FILE" 2>&1 &
                        local dasheng_pid=$!
                        echo "$dasheng_pid" > "$DASHENG_PID_FILE"

                        # 懒加载：导入 + uvicorn 启动即就绪
                        local dasheng_max_wait=$START_WAIT_NO_PRELOAD
                        local dasheng_count=0
                        local dasheng_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local dasheng_ready=0
                        while [ $dasheng_count -lt $dasheng_max_wait ]; do
                            if kill -0 "$dasheng_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$DASHENG_PORT/health" >/dev/null 2>&1; then
                                    print_success "Dasheng-AudioGen 已启动 (PID: $dasheng_pid, 端口: $DASHENG_PORT)"
                                    dasheng_ready=1
                                    break
                                fi
                            else
                                print_warn "Dasheng 启动失败，请检查日志: $DASHENG_LOG_FILE"
                                rm -f "$DASHENG_PID_FILE"
                                break
                            fi
                            sleep 1
                            dasheng_count=$((dasheng_count + 1))
                            printf "\r  %s  Dasheng 启动中... %d/%d 秒" "${dasheng_spin:$((dasheng_count % 10)):1}" "$dasheng_count" "$dasheng_max_wait"
                        done
                        if [ "$dasheng_ready" = "0" ] && kill -0 "$dasheng_pid" 2>/dev/null; then
                            echo ""
                            print_warn "Dasheng ${dasheng_max_wait}s 内未就绪，进程仍在后台启动中"
                            print_info "稍后用 '$0 status' 确认；若长期未就绪请检查日志: $DASHENG_LOG_FILE"
                            DASHENG_START_OK=0
                        elif [ "$dasheng_ready" = "0" ]; then
                            DASHENG_START_OK=0
                        else
                            DASHENG_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 Breeze TTS 2 独立服务（四模式 TTS）
                echo "----------------------------------------"
                print_step "正在检查 Breeze TTS 2 独立服务..."

                if echo ",$_RETIRED_SVC," | grep -q ",breeze,"; then
                                                print_info "breeze 已下架（catalog: retired），跳过启动"
                        BREEZE_START_OK=0   # 已下架不计入"全部启动成功"
                    elif is_breeze_running; then
                    local breeze_pid=$(cat "$BREEZE_PID_FILE" 2>/dev/null)
                    print_success "Breeze TTS 2 已在运行 (PID: $breeze_pid)"
                    BREEZE_START_OK=1
                else
                    if [ ! -f "$BREEZE_SCRIPT" ]; then
                        print_warn "Breeze 服务脚本不存在，跳过"
                        BREEZE_START_OK=0
                    else
                        print_step "正在启动 Breeze TTS 2 独立服务 (端口: $BREEZE_PORT)..."

                        _cleanup_before_start "$BREEZE_PID_FILE" "$BREEZE_PORT" "Breeze"

                        cd "$SCRIPT_DIR"
                        # 主 .venv；breeze-tts 代码与 lib/breeze_deps 由服务脚本自行入 sys.path
                        rotate_stdout_log "$BREEZE_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$BREEZE_GPU_CANDIDATES" GPU_CANDIDATES="$BREEZE_GPU_CANDIDATES" GPU_ID="$BREEZE_GPU" nohup python "$BREEZE_SCRIPT" >> "$BREEZE_STDOUT_FILE" 2>&1 &
                        local breeze_pid=$!
                        echo "$breeze_pid" > "$BREEZE_PID_FILE"

                        # 懒加载：导入 + uvicorn 启动即就绪
                        local breeze_max_wait=$START_WAIT_NO_PRELOAD
                        local breeze_count=0
                        local breeze_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local breeze_ready=0
                        while [ $breeze_count -lt $breeze_max_wait ]; do
                            if kill -0 "$breeze_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$BREEZE_PORT/health" >/dev/null 2>&1; then
                                    print_success "Breeze TTS 2 已启动 (PID: $breeze_pid, 端口: $BREEZE_PORT)"
                                    breeze_ready=1
                                    break
                                fi
                            else
                                print_warn "Breeze 启动失败，请检查日志: $BREEZE_LOG_FILE"
                                rm -f "$BREEZE_PID_FILE"
                                break
                            fi
                            sleep 1
                            breeze_count=$((breeze_count + 1))
                            printf "\r  %s  Breeze 启动中... %d/%d 秒" "${breeze_spin:$((breeze_count % 10)):1}" "$breeze_count" "$breeze_max_wait"
                        done
                        if [ "$breeze_ready" = "0" ] && kill -0 "$breeze_pid" 2>/dev/null; then
                            print_warn "Breeze ${breeze_max_wait}s 内未就绪，进程仍在后台启动中"
                            BREEZE_START_OK=0
                        elif [ "$breeze_ready" = "0" ]; then
                            BREEZE_START_OK=0
                        else
                            BREEZE_START_OK=1
                        fi
                    fi
                fi

                # 自动启动 Ming-3.0-tts 独立服务（七模式 TTS，44.1kHz）
                echo "----------------------------------------"
                print_step "正在检查 Ming-3.0-tts 独立服务..."

                if echo ",$_RETIRED_SVC," | grep -q ",mingtts,"; then
                                                print_info "mingtts 已下架（catalog: retired），跳过启动"
                        MINGTTS_START_OK=0   # 已下架不计入"全部启动成功"
                    elif is_mingtts_running; then
                    local mingtts_pid=$(cat "$MINGTTS_PID_FILE" 2>/dev/null)
                    print_success "Ming-3.0-tts 已在运行 (PID: $mingtts_pid)"
                    MINGTTS_START_OK=1
                else
                    if [ ! -f "$MINGTTS_SCRIPT" ] || [ ! -x "$MINGTTS_VENV/bin/python" ]; then
                        print_warn "Ming-3.0-tts 部署不完整（脚本或 venv 缺失），跳过"
                        MINGTTS_START_OK=0
                    else
                        print_step "正在启动 Ming-3.0-tts 独立服务 (端口: $MINGTTS_PORT)..."

                        _cleanup_before_start "$MINGTTS_PID_FILE" "$MINGTTS_PORT" "Ming-3.0-tts"

                        cd "$SCRIPT_DIR"
                        # 独立 venv（Python 3.11 + torch 2.6.0 + pynini），不经主 .venv
                        rotate_stdout_log "$MINGTTS_STDOUT_FILE"
                        CUDA_VISIBLE_DEVICES="$MINGTTS_GPU_CANDIDATES" GPU_CANDIDATES="$MINGTTS_GPU_CANDIDATES" GPU_ID="$MINGTTS_GPU" nohup "$MINGTTS_VENV/bin/python" "$MINGTTS_SCRIPT" >> "$MINGTTS_STDOUT_FILE" 2>&1 &
                        local mingtts_pid=$!
                        echo "$mingtts_pid" > "$MINGTTS_PID_FILE"

                        # 懒加载：导入 + uvicorn 启动即就绪
                        local mingtts_max_wait=$START_WAIT_NO_PRELOAD
                        local mingtts_count=0
                        local mingtts_spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
                        local mingtts_ready=0
                        while [ $mingtts_count -lt $mingtts_max_wait ]; do
                            if kill -0 "$mingtts_pid" 2>/dev/null; then
                                if curl -s "http://127.0.0.1:$MINGTTS_PORT/health" >/dev/null 2>&1; then
                                    print_success "Ming-3.0-tts 已启动 (PID: $mingtts_pid, 端口: $MINGTTS_PORT)"
                                    mingtts_ready=1
                                    break
                                fi
                            else
                                print_warn "Ming-3.0-tts 启动失败，请检查日志: $MINGTTS_LOG_FILE"
                                rm -f "$MINGTTS_PID_FILE"
                                break
                            fi
                            sleep 1
                            mingtts_count=$((mingtts_count + 1))
                            printf "\r  %s  Ming-3.0-tts 启动中... %d/%d 秒" "${mingtts_spin:$((mingtts_count % 10)):1}" "$mingtts_count" "$mingtts_max_wait"
                        done
                        if [ "$mingtts_ready" = "0" ] && kill -0 "$mingtts_pid" 2>/dev/null; then
                            print_warn "Ming-3.0-tts ${mingtts_max_wait}s 内未就绪，进程仍在后台启动中"
                            MINGTTS_START_OK=0
                        elif [ "$mingtts_ready" = "0" ]; then
                            MINGTTS_START_OK=0
                        else
                            MINGTTS_START_OK=1
                        fi
                    fi
                fi

                echo ""
                # 汇总各服务实际就绪状态（健康检查通过=1，超时/失败=0）
                # 任意子服务未就绪时，明确提示而非打印「全部成功」误导
                local _all_ok=1
                for _v in OMNIVOICE_START_OK PILOTTS_START_OK GPTSOVITS_START_OK FISHSPEECH_START_OK SEEDVC_START_OK MEANVC_START_OK VEVO_START_OK SOVITS_START_OK YUE_START_OK DASHENG_START_OK VOXCPM_START_OK DOTSTTS_START_OK INDEXTTS_START_OK; do
                    eval "_val=\${$_v:-1}"
                    [ "$_val" = "0" ] && _all_ok=0
                done

                echo "========================================"
                if [ "$_all_ok" = "1" ]; then
                    echo "      全部服务启动成功"
                else
                    echo "      部分服务未就绪，请查看上方提示"
                fi
                echo "========================================"
                print_success "主服务状态: 运行中 (PID: $new_pid, 端口: $PORT, GPU: $MAIN_GPUS)"
                # 子服务状态按实际就绪标记打印（运行中 / 未就绪）
                if [ "${OMNIVOICE_START_OK:-1}" = "1" ]; then
                    print_info "OmniVoice 服务: 运行中 (PID: $(cat $OMNIVOICE_PID_FILE 2>/dev/null || echo ?), 端口: $OMNIVOICE_PORT, GPU: $OMNIVOICE_GPU)"
                else
                    print_error "OmniVoice 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                print_info "CosyVoice 服务: 已下架（catalog: retired）"
                if [ "${VOXCPM_START_OK:-1}" = "1" ]; then
                    print_info "VoxCPM 服务: 运行中 (PID: $(cat $VOXCPM_PID_FILE 2>/dev/null || echo ?), 端口: $VOXCPM_PORT, GPU: $VOXCPM_GPU)"
                else
                    print_error "VoxCPM 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                if [ "${DOTSTTS_START_OK:-1}" = "1" ]; then
                    print_info "dots.tts 服务: 运行中 (PID: $(cat $DOTSTTS_PID_FILE 2>/dev/null || echo ?), 端口: $DOTSTTS_PORT, GPU: $DOTSTTS_GPU)"
                else
                    print_error "dots.tts 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                print_info "Qwen3-TTS 服务: 已下架（catalog: retired）"
                if [ "${INDEXTTS_START_OK:-1}" = "1" ]; then
                    print_info "IndexTTS 服务: 运行中 (PID: $(cat $INDEXTTS_PID_FILE 2>/dev/null || echo ?), 端口: $INDEXTTS_PORT, GPU: $INDEXTTS_GPU)"
                else
                    print_error "IndexTTS 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                if [ "${PILOTTS_START_OK:-1}" = "1" ]; then
                    print_info "PilotTTS 服务: 运行中 (PID: $(cat $PILOTTS_PID_FILE 2>/dev/null || echo ?), 端口: $PILOTTS_PORT, GPU: $PILOTTS_GPU)"
                else
                    print_error "PilotTTS 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                if [ "${GPTSOVITS_START_OK:-1}" = "1" ]; then
                    print_info "GPT-SoVITS 服务: 运行中 (PID: $(cat $GPTSOVITS_PID_FILE 2>/dev/null || echo ?), 端口: $GPTSOVITS_PORT, GPU: $GPTSOVITS_GPU)"
                else
                    print_error "GPT-SoVITS 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                if [ "${FISHSPEECH_START_OK:-1}" = "1" ]; then
                    print_info "Fish-Speech 服务: 运行中 (PID: $(cat $FISHSPEECH_PID_FILE 2>/dev/null || echo ?), 端口: $FISHSPEECH_PORT, GPU: $FISHSPEECH_GPU)"
                else
                    print_error "Fish-Speech 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                print_info "FireRedTTS3 服务: 已下架（catalog: retired）"
                if [ "${SEEDVC_START_OK:-1}" = "1" ]; then
                    print_info "Seed-VC 服务: 运行中 (PID: $(cat $SEEDVC_PID_FILE 2>/dev/null || echo ?), 端口: $SEEDVC_PORT, GPU: $SEEDVC_GPU)"
                else
                    print_error "Seed-VC 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                if [ "${MEANVC_START_OK:-1}" = "1" ]; then
                    print_info "MeanVC 服务: 运行中 (PID: $(cat $MEANVC_PID_FILE 2>/dev/null || echo ?), 端口: $MEANVC_PORT, GPU: $MEANVC_GPU)"
                else
                    print_error "MeanVC 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                if [ "${VEVO_START_OK:-1}" = "1" ]; then
                    print_info "Vevo 服务: 运行中 (PID: $(cat $VEVO_PID_FILE 2>/dev/null || echo ?), 端口: $VEVO_PORT, GPU: $VEVO_GPU)"
                else
                    print_error "Vevo 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                if [ "${SOVITS_START_OK:-1}" = "1" ]; then
                    print_info "so-vits-svc 服务: 运行中 (PID: $(cat $SOVITS_PID_FILE 2>/dev/null || echo ?), 端口: $SOVITS_PORT, GPU: $SOVITS_GPU)"
                else
                    print_error "so-vits-svc 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                print_info "AuK 服务: 已下架（catalog: retired）"
                if [ "${YUE_START_OK:-1}" = "1" ]; then
                    print_info "YuE2 服务: 运行中 (PID: $(cat $YUE_PID_FILE 2>/dev/null || echo ?), 端口: $YUE_PORT, GPU: $YUE_GPU)"
                else
                    print_error "YuE2 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                if [ "${DASHENG_START_OK:-1}" = "1" ]; then
                    print_info "Dasheng-AudioGen 服务: 运行中 (PID: $(cat $DASHENG_PID_FILE 2>/dev/null || echo ?), 端口: $DASHENG_PORT, GPU: $DASHENG_GPU)"
                else
                    print_error "Dasheng-AudioGen 服务: 未就绪（启动超时或失败，见上方提示）"
                fi
                print_info "前端页面: ${protocol}://$HOST:$PORT"
                print_info "API文档:  ${protocol}://$HOST:$PORT/docs"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status"
                echo "  查看日志: tail -f $LOG_FILE"
                echo "  停止服务: $0 stop"
                echo ""
                print_info "OmniVoice 独立服务:"
                echo "  单独启动: $0 start-omnivoice"
                echo "  单独停止: $0 stop-omnivoice"
                echo "  查看状态: $0 status-omnivoice"
                echo "  查看日志: tail -f $OMNIVOICE_LOG_FILE"
                echo ""
                print_info "cosyvoice 已下架（catalog: retired），回滚请改 catalog kind"
                echo ""
                print_info "PilotTTS 独立服务:"
                echo "  单独启动: $0 start-pilottts"
                echo "  单独停止: $0 stop-pilottts"
                echo "  查看状态: $0 status-pilottts"
                echo "  查看日志: tail -f $PILOTTS_LOG_FILE"
                echo ""
                print_info "GPT-SoVITS 独立服务:"
                echo "  单独启动: $0 start-gptsovits"
                echo "  单独停止: $0 stop-gptsovits"
                echo "  查看状态: $0 status-gptsovits"
                echo "  查看日志: tail -f $GPTSOVITS_LOG_FILE"
                echo ""
                print_info "Fish-Speech 独立服务:"
                echo "  单独启动: $0 start-fishspeech"
                echo "  单独停止: $0 stop-fishspeech"
                echo "  查看状态: $0 status-fishspeech"
                echo "  查看日志: tail -f $FISHSPEECH_LOG_FILE"
                echo ""
                print_info "fireredtts3 已下架（catalog: retired），回滚请改 catalog kind"
                echo ""
                print_info "Seed-VC 独立服务（音声转换）:"
                echo "  单独启动: $0 start-seedvc"
                echo "  单独停止: $0 stop-seedvc"
                echo "  查看状态: $0 status-seedvc"
                echo "  查看日志: tail -f $SEEDVC_LOG_FILE"
                echo ""
                print_info "MeanVC 独立服务（音声转换）:"
                echo "  单独启动: $0 start-meanvc"
                echo "  单独停止: $0 stop-meanvc"
                echo "  查看状态: $0 status-meanvc"
                echo "  查看日志: tail -f $MEANVC_LOG_FILE"
                echo ""
                print_info "Vevo 独立服务（音声转换）:"
                echo "  单独启动: $0 start-vevo"
                echo "  单独停止: $0 stop-vevo"
                echo "  查看状态: $0 status-vevo"
                echo "  查看日志: tail -f $VEVO_LOG_FILE"
                echo ""
                print_info "so-vits-svc 独立服务（歌声转换+训练）:"
                echo "  单独启动: $0 start-sovits"
                echo "  单独停止: $0 stop-sovits"
                echo "  查看状态: $0 status-sovits"
                echo "  查看日志: tail -f $SOVITS_LOG_FILE"
                echo ""
                print_info "auk 已下架（catalog: retired），回滚请改 catalog kind"
                echo ""
                print_info "YuE2 独立服务（歌曲生成）:"
                echo "  单独启动: $0 start-yue"
                echo "  单独停止: $0 stop-yue"
                echo "  查看状态: $0 status-yue"
                echo ""
                print_info "Dasheng-AudioGen 独立服务:"
                echo "  单独启动: $0 start-dasheng"
                echo "  单独停止: $0 stop-dasheng"
                echo "  查看状态: $0 status-dasheng"
                echo "  查看日志: tail -f $DASHENG_LOG_FILE"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "服务启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $LOG_FILE"
            rm -f "$PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/60 秒" "${spin:$((count % 10)):1}" "$count"
    done

    echo ""
    echo ""
    print_warn "服务启动超时 (30秒)"
    print_info "可能原因:"
    echo "  1. 模型加载时间较长"
    echo "  2. 端口被占用: $PORT"
    echo "  3. 依赖包缺失"
    echo ""
    print_info "查看详细日志:"
    echo "  tail -n 100 $LOG_FILE"
    exit 1
}
do_stop() {
    echo ""
    echo "========================================"
    echo "      VersTTS 服务停止"
    echo "========================================"
    echo ""

    # 先清扫 worker 孤儿（supervisor 被 kill -9 后的遗留，占着整卡显存）
    sweep_orphan_workers

    # 停止主服务
    local pid
    pid=$(get_pid)

    if [ -z "$pid" ]; then
        print_info "PID 文件不存在，尝试按端口查找主服务..."
    else
        if ! kill -0 "$pid" 2>/dev/null; then
            print_warn "主服务未运行 (PID: $pid 已失效)"
            rm -f "$PID_FILE"
        else
            print_info "发现主服务运行中 (PID: $pid)"
            stop_pid "$pid" "主服务"
            rm -f "$PID_FILE"
        fi
    fi

    # 兜底：按端口查找仍在监听的孤儿进程（PID 文件脱节时关键）
    local port_pids
    port_pids=$(get_pid_by_port "$PORT")
    if [ -n "$port_pids" ]; then
        print_warn "端口 ${PORT} 仍被占用，按端口清理孤儿进程: ${port_pids}"
        for opid in $port_pids; do
            stop_pid "$opid" "孤儿进程"
        done
        rm -f "$PID_FILE"
        # 再确认一次端口是否释放
        port_pids=$(get_pid_by_port "$PORT")
        if [ -n "$port_pids" ]; then
            print_warn "端口 ${PORT} 仍被占用 (PID: ${port_pids})，可能无权限终止，请手动处理"
        else
            print_success "端口 ${PORT} 已释放"
        fi
    fi

    echo ""
    # 停止 OmniVoice 独立服务
    stop_service omnivoice

    echo ""
    # 停止 PilotTTS 独立服务
    stop_service pilottts

    echo ""
    # 停止 GPT-SoVITS 独立服务
    stop_service gptsovits

    echo ""
    # 停止 Fish-Speech 独立服务
    stop_service fishspeech

    echo ""
    # 停止 FireRedTTS3 独立服务
    # 评审 2567602 #3061：retired 只是"不再新拉起"，不等于"无需清理"——
    # 历史遗留进程仍占显存/端口（cosyvoice notes 已确认曾有进程在跑）。
    # 幂等清理：无进程时 stop_service 只打印"未运行"。
    stop_service fireredtts3

    echo ""
    # 停止 Seed-VC 独立服务
    stop_service seedvc

    echo ""
    # 停止 MeanVC 独立服务
    stop_service meanvc

    echo ""
    # 停止 Vevo 独立服务
    stop_service vevo

    echo ""
    # 停止 so-vits-svc 独立服务
    stop_service sovits

    echo ""
    # 停止 AuK 独立服务
    stop_service auk

    echo ""
    # 停止 YuE2 独立服务
    stop_service yue
    stop_service dasheng

    echo ""
    # 停止 CosyVoice 独立服务
    # 评审 2567602 #3061：retired 只是"不再新拉起"，不等于"无需清理"——
    # 历史遗留进程仍占显存/端口（cosyvoice notes 已确认曾有进程在跑）。
    # 幂等清理：无进程时 stop_service 只打印"未运行"。
    stop_service cosyvoice

    echo ""
    # 停止拆出的本地引擎子服务
    stop_service voxcpm
    stop_service dotstts
    # 评审 2567602 #3061：retired 只是"不再新拉起"，不等于"无需清理"——
    # 历史遗留进程仍占显存/端口（cosyvoice notes 已确认曾有进程在跑）。
    # 幂等清理：无进程时 stop_service 只打印"未运行"。
    stop_service qwen3tts
    stop_service indextts
}

# 只停止主服务（子服务保持运行）
do_stop_main() {
    echo ""
    echo "========================================"
    echo "      停止主服务（子服务保持运行）"
    echo "========================================"
    echo ""

    local pid
    pid=$(get_pid)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        stop_pid "$pid" "主服务"
        rm -f "$PID_FILE"
    else
        [ -n "$pid" ] && rm -f "$PID_FILE"
        print_info "主服务未运行"
    fi

    # 兜底：清理占用端口的孤儿进程
    local port_pids
    port_pids=$(get_pid_by_port "$PORT")
    if [ -n "$port_pids" ]; then
        print_warn "端口 ${PORT} 仍被占用，按端口清理孤儿进程: ${port_pids}"
        for opid in $port_pids; do
            stop_pid "$opid" "孤儿进程"
        done
        rm -f "$PID_FILE"
    fi
    print_success "主服务停止完成"
}

# 重启服务
do_restart() {
    echo ""
    echo "========================================"
    echo "      VersTTS 服务重启"
    echo "========================================"
    echo ""

    local pid
    pid=$(get_pid)

    echo "【阶段 1/15】停止主服务"
    echo "----------------------------------------"

    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        print_info "发现运行中的主服务 (PID: $pid)"
        print_step "正在停止主服务..."
        kill "$pid" 2>/dev/null || true

        local count=0
        while [ $count -lt 10 ]; do
            if ! kill -0 "$pid" 2>/dev/null; then
                print_success "主服务已停止"
                break
            fi
            sleep 1
            count=$((count + 1))
            echo -n "."
        done

        if kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_warn "执行强制停止..."
            kill -9 "$pid" 2>/dev/null || true
            print_success "主服务已强制停止"
        fi

        rm -f "$PID_FILE"
        echo ""
        print_step "等待 2 秒确保端口释放..."
        sleep 2
    else
        if [ -n "$pid" ]; then
            print_warn "发现残留PID文件 (PID: $pid)，进程已不存在"
            rm -f "$PID_FILE"
        else
            print_info "没有运行中的主服务"
        fi
    fi

    print_success "主服务停止完成"
    echo ""

    # 阶段1.5: 停止 OmniVoice
    echo "【阶段 2/15】停止 OmniVoice 服务"
    echo "----------------------------------------"
    stop_service omnivoice

    # 阶段1.6: 停止 PilotTTS
    echo "【阶段 3/15】停止 PilotTTS 服务"
    echo "----------------------------------------"
    stop_service pilottts

    # 阶段1.7: 停止 CosyVoice
    echo "【阶段 4/15】停止 CosyVoice 服务"
    echo "----------------------------------------"
    # 评审 2567602 #3061：retired 只是"不再新拉起"，不等于"无需清理"——
    # 历史遗留进程仍占显存/端口（cosyvoice notes 已确认曾有进程在跑）。
    # 幂等清理：无进程时 stop_service 只打印"未运行"。
    stop_service cosyvoice

    # 阶段1.8: 停止 GPT-SoVITS
    echo "【阶段 5/15】停止 GPT-SoVITS 服务"
    echo "----------------------------------------"
    stop_service gptsovits

    # 阶段1.9: 停止 Fish-Speech
    echo "【阶段 6/15】停止 Fish-Speech 服务"
    echo "----------------------------------------"
    stop_service fishspeech

    # 阶段1.10: 停止 FireRedTTS3（此前遗漏，导致 restart 不重启该服务）
    echo "【阶段 7/15】停止 FireRedTTS3 服务"
    echo "----------------------------------------"
    # 评审 2567602 #3061：retired 只是"不再新拉起"，不等于"无需清理"——
    # 历史遗留进程仍占显存/端口（cosyvoice notes 已确认曾有进程在跑）。
    # 幂等清理：无进程时 stop_service 只打印"未运行"。
    stop_service fireredtts3

    # 停止 Seed-VC（音声转换）
    echo "【阶段 8/15】停止 Seed-VC 服务"
    echo "----------------------------------------"
    stop_service seedvc

    # 停止 MeanVC（音声转换）
    echo "【阶段 9/15】停止 MeanVC 服务"
    echo "----------------------------------------"
    stop_service meanvc

    # 停止 Vevo（音声转换）
    echo "【阶段 10/15】停止 Vevo 服务"
    echo "----------------------------------------"
    stop_service vevo

    # 停止 so-vits-svc（歌声转换+训练）
    echo "【阶段 11/15】停止 so-vits-svc 服务"
    echo "----------------------------------------"
    stop_service sovits

    # 停止 AuK（语音生成+编辑）
    echo "【阶段 12/15】停止 AuK 服务"
    echo "----------------------------------------"
    stop_service auk

    # 停止 YuE2（歌曲生成）
    echo "【阶段 13/15】停止 YuE2 服务"
    echo "----------------------------------------"
    stop_service yue

    # 停止 Dasheng（音效生成）
    echo "【阶段 14/15】停止 Dasheng 服务"
    echo "----------------------------------------"
    stop_service dasheng

    # 停止 Breeze TTS 2（此前 restart 漏停，导致改动后旧进程继续驻留）
    echo "【阶段 14.5/15】停止 Breeze TTS 2 服务"
    echo "----------------------------------------"
    # 评审 2567602 #3061：retired 只是"不再新拉起"，不等于"无需清理"——
    # 历史遗留进程仍占显存/端口（cosyvoice notes 已确认曾有进程在跑）。
    # 幂等清理：无进程时 stop_service 只打印"未运行"。
    stop_service breeze

    # 停止 Ming-3.0-tts（七模式 TTS）
    echo "【阶段 14.6/15】停止 Ming-3.0-tts 服务"
    echo "----------------------------------------"
    # 评审 2567602 #3061：retired 只是"不再新拉起"，不等于"无需清理"——
    # 历史遗留进程仍占显存/端口（cosyvoice notes 已确认曾有进程在跑）。
    # 幂等清理：无进程时 stop_service 只打印"未运行"。
    stop_service mingtts

    # 停止拆出的本地引擎子服务
    echo "【阶段 15/15】停止 VoxCPM/dots.tts/Qwen3-TTS/IndexTTS 服务"
    echo "----------------------------------------"
    stop_service voxcpm
    stop_service dotstts
    # 评审 2567602 #3061：retired 只是"不再新拉起"，不等于"无需清理"——
    # 历史遗留进程仍占显存/端口（cosyvoice notes 已确认曾有进程在跑）。
    # 幂等清理：无进程时 stop_service 只打印"未运行"。
    stop_service qwen3tts
    stop_service indextts

    echo ""
    print_success "全部服务停止完成"
    echo ""

    # 阶段2: 启动服务（do_start 会自动启动全部子服务）
    echo "【阶段 15/15】启动全部服务"
    echo "----------------------------------------"
    do_start
}

# 查看状态
do_status() {
    echo ""
    echo "========================================"
    echo "      VersTTS 服务状态"
    echo "========================================"
    echo ""

    local pid
    pid=$(get_pid)

    if [ -z "$pid" ]; then
        print_warn "服务未运行"
        print_info "PID 文件: 不存在"
        echo ""
        print_info "启动服务:"
        echo "  $0 start"
        exit 0
    fi

    if kill -0 "$pid" 2>/dev/null; then
        # 检测是否启用 HTTPS（检查 uvicorn 进程参数）
        local proc_protocol="http"
        if ps -p "$pid" -o args= | grep -q "\-\-ssl"; then
            proc_protocol="https"
        fi
        
        local status_curl_opts="-s"
        if [ "$proc_protocol" = "https" ]; then
            status_curl_opts="-sk"
        fi
        local status_health_url="${proc_protocol}://$HOST:$PORT/health"

        print_success "主服务运行中"
        print_info "进程PID:  $pid"
        print_info "启动时间: $(ps -o lstart= -p "$pid" 2>/dev/null || echo "未知")"
        print_info "运行时长: $(ps -o etime= -p "$pid" 2>/dev/null || echo "未知")"
        echo ""

        print_step "执行主服务健康检查..."
        local health
        health=$(curl $status_curl_opts "$status_health_url" 2>/dev/null || echo "")
        if [ -n "$health" ]; then
            print_success "主服务健康检查通过"
            echo ""
            echo "$health" | python -m json.tool 2>/dev/null || echo "$health"
        else
            print_error "主服务健康检查失败"
            print_info "服务进程存在但无法响应请求"
        fi
        echo ""
        print_info "主服务地址:"
        echo "  前端页面: http://$HOST:$PORT"
        echo "  API文档:  http://$HOST:$PORT/docs"
        echo "  健康检查: http://$HOST:$PORT/health"
        print_info "主服务日志: $LOG_FILE"
        echo ""
    else
        print_error "主服务未运行 (PID 文件残留)"
        print_warn "PID 文件中记录的进程已失效: $pid"
        print_step "清理残留的PID文件..."
        rm -f "$PID_FILE"
        print_success "清理完成"
        echo ""
        print_info "启动主服务:"
        echo "  $0 start"
    fi

    # 检查 OmniVoice 服务状态
    echo "----------------------------------------"
    print_step "OmniVoice 独立服务状态:"
    echo "----------------------------------------"
    if is_omnivoice_running; then
        local ov_pid=$(cat "$OMNIVOICE_PID_FILE" 2>/dev/null)
        print_success "OmniVoice 运行中 (PID: $ov_pid, 端口: $OMNIVOICE_PORT)"
        
        local ov_health
        ov_health=$(curl -s "http://127.0.0.1:$OMNIVOICE_PORT/health" 2>/dev/null || echo "")
        if [ -n "$ov_health" ]; then
            print_success "OmniVoice 健康检查通过"
            echo "$ov_health" | python -m json.tool 2>/dev/null || echo "$ov_health"
        else
            print_error "OmniVoice 健康检查失败"
        fi
        print_info "OmniVoice 日志: $OMNIVOICE_LOG_FILE"
    else
        print_warn "OmniVoice 未运行"
    fi

    # 检查 VoxCPM 服务状态
    echo "----------------------------------------"
    print_step "VoxCPM 独立服务状态:"
    echo "----------------------------------------"
    if is_voxcpm_running; then
        local vc_pid=$(cat "$VOXCPM_PID_FILE" 2>/dev/null)
        print_success "VoxCPM 运行中 (PID: $vc_pid, 端口: $VOXCPM_PORT)"

        local vc_health
        vc_health=$(curl -s "http://127.0.0.1:$VOXCPM_PORT/health" 2>/dev/null || echo "")
        if [ -n "$vc_health" ]; then
            print_success "VoxCPM 健康检查通过"
            echo "$vc_health" | python -m json.tool 2>/dev/null || echo "$vc_health"
        else
            print_error "VoxCPM 健康检查失败"
        fi
        print_info "VoxCPM 日志: $VOXCPM_STDOUT_FILE"
    else
        print_warn "VoxCPM 未运行"
    fi

    # 检查 dots.tts 服务状态
    echo "----------------------------------------"
    print_step "dots.tts 独立服务状态:"
    echo "----------------------------------------"
    if is_dotstts_running; then
        local dt_pid=$(cat "$DOTSTTS_PID_FILE" 2>/dev/null)
        print_success "dots.tts 运行中 (PID: $dt_pid, 端口: $DOTSTTS_PORT)"

        local dt_health
        dt_health=$(curl -s "http://127.0.0.1:$DOTSTTS_PORT/health" 2>/dev/null || echo "")
        if [ -n "$dt_health" ]; then
            print_success "dots.tts 健康检查通过"
            echo "$dt_health" | python -m json.tool 2>/dev/null || echo "$dt_health"
        else
            print_error "dots.tts 健康检查失败"
        fi
        print_info "dots.tts 日志: $DOTSTTS_STDOUT_FILE"
    else
        print_warn "dots.tts 未运行"
    fi

    # 检查 Qwen3-TTS 服务状态
    echo "----------------------------------------"
    print_step "Qwen3-TTS 独立服务状态:"
    echo "----------------------------------------"
    if is_qwen3tts_running; then
        local q3_pid=$(cat "$QWEN3TTS_PID_FILE" 2>/dev/null)
        print_success "Qwen3-TTS 运行中 (PID: $q3_pid, 端口: $QWEN3TTS_PORT)"

        local q3_health
        q3_health=$(curl -s "http://127.0.0.1:$QWEN3TTS_PORT/health" 2>/dev/null || echo "")
        if [ -n "$q3_health" ]; then
            print_success "Qwen3-TTS 健康检查通过"
            echo "$q3_health" | python -m json.tool 2>/dev/null || echo "$q3_health"
        else
            print_error "Qwen3-TTS 健康检查失败"
        fi
        print_info "Qwen3-TTS 日志: $QWEN3TTS_STDOUT_FILE"
    else
        print_warn "Qwen3-TTS 未运行"
    fi

    # 检查 IndexTTS 服务状态
    echo "----------------------------------------"
    print_step "IndexTTS 独立服务状态:"
    echo "----------------------------------------"
    if is_indextts_running; then
        local ix_pid=$(cat "$INDEXTTS_PID_FILE" 2>/dev/null)
        print_success "IndexTTS 运行中 (PID: $ix_pid, 端口: $INDEXTTS_PORT)"

        local ix_health
        ix_health=$(curl -s "http://127.0.0.1:$INDEXTTS_PORT/health" 2>/dev/null || echo "")
        if [ -n "$ix_health" ]; then
            print_success "IndexTTS 健康检查通过"
            echo "$ix_health" | python -m json.tool 2>/dev/null || echo "$ix_health"
        else
            print_error "IndexTTS 健康检查失败"
        fi
        print_info "IndexTTS 日志: $INDEXTTS_STDOUT_FILE"
    else
        print_warn "IndexTTS 未运行"
    fi

    # 检查 PilotTTS 服务状态
    echo "----------------------------------------"
    print_step "PilotTTS 独立服务状态:"
    echo "----------------------------------------"
    if is_pilottts_running; then
        local pt_pid=$(cat "$PILOTTS_PID_FILE" 2>/dev/null)
        print_success "PilotTTS 运行中 (PID: $pt_pid, 端口: $PILOTTS_PORT)"

        local pt_health
        pt_health=$(curl -s "http://127.0.0.1:$PILOTTS_PORT/health" 2>/dev/null || echo "")
        if [ -n "$pt_health" ]; then
            print_success "PilotTTS 健康检查通过"
            echo "$pt_health" | python -m json.tool 2>/dev/null || echo "$pt_health"
        else
            print_error "PilotTTS 健康检查失败"
        fi
        print_info "PilotTTS 日志: $PILOTTS_LOG_FILE"
    else
        print_warn "PilotTTS 未运行"
    fi

    # 检查 CosyVoice 服务状态
    echo "----------------------------------------"
    print_step "CosyVoice 独立服务状态:"
    echo "----------------------------------------"
    if is_cosyvoice_running; then
        local cv_pid=$(cat "$COSYVOICE_PID_FILE" 2>/dev/null)
        print_success "CosyVoice 运行中 (PID: $cv_pid, 端口: $COSYVOICE_PORT)"

        local cv_health
        cv_health=$(curl -s "http://127.0.0.1:$COSYVOICE_PORT/health" 2>/dev/null || echo "")
        if [ -n "$cv_health" ]; then
            print_success "CosyVoice 健康检查通过"
            echo "$cv_health" | python -m json.tool 2>/dev/null || echo "$cv_health"
        else
            print_error "CosyVoice 健康检查失败"
        fi
        print_info "CosyVoice 日志: $COSYVOICE_LOG_FILE"
    else
        print_warn "CosyVoice 未运行"
    fi

    # 检查 GPT-SoVITS 服务状态
    echo "----------------------------------------"
    print_step "GPT-SoVITS 独立服务状态:"
    echo "----------------------------------------"
    if is_gptsovits_running; then
        local gs_pid=$(cat "$GPTSOVITS_PID_FILE" 2>/dev/null)
        print_success "GPT-SoVITS 运行中 (PID: $gs_pid, 端口: $GPTSOVITS_PORT)"

        local gs_health
        gs_health=$(curl -s "http://127.0.0.1:$GPTSOVITS_PORT/health" 2>/dev/null || echo "")
        if [ -n "$gs_health" ]; then
            print_success "GPT-SoVITS 健康检查通过"
            echo "$gs_health" | python -m json.tool 2>/dev/null || echo "$gs_health"
        else
            print_error "GPT-SoVITS 健康检查失败"
        fi
        print_info "GPT-SoVITS 日志: $GPTSOVITS_LOG_FILE"
    else
        print_warn "GPT-SoVITS 未运行"
    fi

    # 检查 Fish-Speech 服务状态
    echo "----------------------------------------"
    print_step "Fish-Speech 独立服务状态:"
    echo "----------------------------------------"
    if is_fishspeech_running; then
        local fs_pid=$(cat "$FISHSPEECH_PID_FILE" 2>/dev/null)
        print_success "Fish-Speech 运行中 (PID: $fs_pid, 端口: $FISHSPEECH_PORT)"

        local fs_health
        fs_health=$(curl -s "http://127.0.0.1:$FISHSPEECH_PORT/health" 2>/dev/null || echo "")
        if [ -n "$fs_health" ]; then
            print_success "Fish-Speech 健康检查通过"
            echo "$fs_health" | python -m json.tool 2>/dev/null || echo "$fs_health"
        else
            print_error "Fish-Speech 健康检查失败"
        fi
        print_info "Fish-Speech 日志: $FISHSPEECH_LOG_FILE"
    else
        print_warn "Fish-Speech 未运行"
    fi

    echo ""
    if is_fireredtts3_running; then
        local fr3_pid=$(cat "$FIREREDTTS3_PID_FILE" 2>/dev/null)
        print_success "FireRedTTS3 运行中 (PID: $fr3_pid, 端口: $FIREREDTTS3_PORT)"

        local fr3_health
        fr3_health=$(curl -s "http://127.0.0.1:$FIREREDTTS3_PORT/health" 2>/dev/null || echo "")
        if [ -n "$fr3_health" ]; then
            print_success "FireRedTTS3 健康检查通过"
            echo "$fr3_health" | python -m json.tool 2>/dev/null || echo "$fr3_health"
        else
            print_error "FireRedTTS3 健康检查失败"
        fi
        print_info "FireRedTTS3 日志: $FIREREDTTS3_LOG_FILE"
    else
        print_warn "FireRedTTS3 未运行"
    fi

    echo ""
    if is_seedvc_running; then
        local svc_pid=$(cat "$SEEDVC_PID_FILE" 2>/dev/null)
        print_success "Seed-VC 运行中 (PID: $svc_pid, 端口: $SEEDVC_PORT)"

        local svc_health
        svc_health=$(curl -s "http://127.0.0.1:$SEEDVC_PORT/health" 2>/dev/null || echo "")
        if [ -n "$svc_health" ]; then
            print_success "Seed-VC 健康检查通过"
            echo "$svc_health" | python -m json.tool 2>/dev/null || echo "$svc_health"
        else
            print_error "Seed-VC 健康检查失败"
        fi
        print_info "Seed-VC 日志: $SEEDVC_LOG_FILE"
    else
        print_warn "Seed-VC 未运行"
    fi

    echo ""
    if is_meanvc_running; then
        local svc_pid=$(cat "$MEANVC_PID_FILE" 2>/dev/null)
        print_success "MeanVC 运行中 (PID: $svc_pid, 端口: $MEANVC_PORT)"

        local svc_health
        svc_health=$(curl -s "http://127.0.0.1:$MEANVC_PORT/health" 2>/dev/null || echo "")
        if [ -n "$svc_health" ]; then
            print_success "MeanVC 健康检查通过"
            echo "$svc_health" | python -m json.tool 2>/dev/null || echo "$svc_health"
        else
            print_error "MeanVC 健康检查失败"
        fi
        print_info "MeanVC 日志: $MEANVC_LOG_FILE"
    else
        print_warn "MeanVC 未运行"
    fi

    echo ""
    if is_vevo_running; then
        local svc_pid=$(cat "$VEVO_PID_FILE" 2>/dev/null)
        print_success "Vevo 运行中 (PID: $svc_pid, 端口: $VEVO_PORT)"

        local svc_health
        svc_health=$(curl -s "http://127.0.0.1:$VEVO_PORT/health" 2>/dev/null || echo "")
        if [ -n "$svc_health" ]; then
            print_success "Vevo 健康检查通过"
            echo "$svc_health" | python -m json.tool 2>/dev/null || echo "$svc_health"
        else
            print_error "Vevo 健康检查失败"
        fi
        print_info "Vevo 日志: $VEVO_LOG_FILE"
    else
        print_warn "Vevo 未运行"
    fi

    echo ""
    if is_sovits_running; then
        local svc_pid=$(cat "$SOVITS_PID_FILE" 2>/dev/null)
        print_success "so-vits-svc 运行中 (PID: $svc_pid, 端口: $SOVITS_PORT)"

        local svc_health
        svc_health=$(curl -s "http://127.0.0.1:$SOVITS_PORT/health" 2>/dev/null || echo "")
        if [ -n "$svc_health" ]; then
            print_success "so-vits-svc 健康检查通过"
            echo "$svc_health" | python -m json.tool 2>/dev/null || echo "$svc_health"
        else
            print_error "so-vits-svc 健康检查失败"
        fi
        print_info "so-vits-svc 日志: $SOVITS_LOG_FILE"
    else
        print_warn "so-vits-svc 未运行"
    fi
}

# ============ 独立服务公共辅助 ============

# 确保 JWT 签名密钥已注入环境（评审 #153：config.py 未注入密钥即拒启）。
# 单独启动的子服务同样会 import backend.config，缺密钥会启动即退出。
# 优先级与 do_start 主流程一致：环境变量 > 持久化文件 .jwt_secret > 自动生成并持久化。
_ensure_jwt_secret() {
    if [ -z "${VERSTTS_JWT_SECRET_KEY:-}" ]; then
        if [ -f "$JWT_SECRET_FILE" ]; then
            VERSTTS_JWT_SECRET_KEY=$(cat "$JWT_SECRET_FILE" 2>/dev/null)
        fi
        if [ -z "${VERSTTS_JWT_SECRET_KEY:-}" ]; then
            print_step "首次启动：自动生成 JWT 签名密钥并持久化到 $JWT_SECRET_FILE ..."
            VERSTTS_JWT_SECRET_KEY=$(python -c "import secrets; print(secrets.token_urlsafe(64))" 2>/dev/null || head -c 64 /dev/urandom | base64 | tr -d '\n=')
            ( umask 077; printf '%s' "$VERSTTS_JWT_SECRET_KEY" > "$JWT_SECRET_FILE" ) || {
                print_error "无法写入 JWT 密钥文件 $JWT_SECRET_FILE，拒绝启动" >&2
                exit 1
            }
            print_success "JWT 密钥已生成并持久化（权限 600，已 gitignore）"
        fi
    fi
    export VERSTTS_JWT_SECRET_KEY
}

# ============ OmniVoice 独立服务管理 ============

# 检查 OmniVoice 服务是否运行
is_omnivoice_running() {
    if [ -f "$OMNIVOICE_PID_FILE" ]; then
        local pid=$(cat "$OMNIVOICE_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            # 进程存活还需确认端口在监听（防僵尸进程误判）
            [ -n "$(get_pid_by_port "$OMNIVOICE_PORT")" ] && return 0
            print_warn "OmniVoice 进程存活 (PID: $pid) 但端口 $OMNIVOICE_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 OmniVoice 独立服务

# 停止 OmniVoice 独立服务

# 查看 OmniVoice 服务状态

# ============ CosyVoice 独立服务管理 ============

# 检查 CosyVoice 服务是否运行
is_cosyvoice_running() {
    if [ -f "$COSYVOICE_PID_FILE" ]; then
        local pid=$(cat "$COSYVOICE_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$COSYVOICE_PORT")" ] && return 0
            print_warn "CosyVoice 进程存活 (PID: $pid) 但端口 $COSYVOICE_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 CosyVoice 独立服务
do_start_cosyvoice() {
    echo ""
    echo "========================================"
    echo "      CosyVoice 独立服务启动"
    echo "========================================"
    echo ""

    resolve_gpu COSYVOICE_GPU "CosyVoice" 4000
    build_gpu_candidates COSYVOICE_GPU

    # 检查是否已在运行
    if is_cosyvoice_running; then
        local current_pid=$(cat "$COSYVOICE_PID_FILE" 2>/dev/null)
        print_warn "CosyVoice 服务已在运行中"
        print_info "当前PID: $current_pid"
        print_info "服务端口: $COSYVOICE_PORT"
        print_info "健康检查: http://127.0.0.1:$COSYVOICE_PORT/health"
        exit 0
    fi

    # 检查服务脚本是否存在
    if [ ! -f "$COSYVOICE_SCRIPT" ]; then
        print_error "CosyVoice 服务脚本不存在: $COSYVOICE_SCRIPT"
        exit 1
    fi

    # 检查 transformers4 目录
    if [ ! -d "$SCRIPT_DIR/lib/transformers4" ]; then
        print_error "transformers4 目录不存在: $SCRIPT_DIR/lib/transformers4"
        print_info "请先安装: pip install --target $SCRIPT_DIR/lib/transformers4 transformers==4.51.3"
        exit 1
    fi

    print_step "激活虚拟环境..."
    source "$VENV_PATH/bin/activate"
    print_success "虚拟环境已激活"

    # 子服务 import backend.config 需要 JWT 密钥，缺密钥会启动即退出（#153）
    _ensure_jwt_secret

    # 加载离线模式环境变量
    if [ "$OFFLINE_MODE" = true ] && [ -f "$ENV_FILE" ]; then
        print_step "加载离线模式环境变量..."
        source "$ENV_FILE"
        print_success "离线模式已启用"
    fi

    # 导出环境变量供 CosyVoice 服务使用
    export COSYVOICE_HOST
    export COSYVOICE_PORT
    export TRANSFORMERS_OFFLINE
    export HF_HUB_OFFLINE
    export HF_HOME
    export HUGGINGFACE_HUB_CACHE
    export TRANSFORMERS_CACHE
    export PRELOAD_COSYVOICE
    export IDLE_TIMEOUT
    export HEARTBEAT_INTERVAL
    export MAIN_HOST="127.0.0.1"
    export MAIN_PORT="$PORT"

    mkdir -p "$SCRIPT_DIR/logs/main" "$SCRIPT_DIR/logs/services"

    print_info "Python 版本: $(python --version 2>&1)"
    echo ""
    print_step "启动 CosyVoice 独立服务..."
    print_info "服务端口: $COSYVOICE_PORT"
    print_info "GPU设备: $COSYVOICE_GPU"
    # 实际 stdout/stderr 输出文件（nohup 重定向目标），日志指引统一指向该文件
    print_info "日志文件: $COSYVOICE_STDOUT_FILE"
    echo ""

    # 后台启动
    cd "$SCRIPT_DIR"
    rotate_stdout_log "$COSYVOICE_STDOUT_FILE"
    CUDA_VISIBLE_DEVICES="$COSYVOICE_GPU_CANDIDATES" GPU_CANDIDATES="$COSYVOICE_GPU_CANDIDATES" GPU_ID="$COSYVOICE_GPU" nohup python "$COSYVOICE_SCRIPT" >> "$COSYVOICE_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$COSYVOICE_PID_FILE"

    print_step "等待服务启动 (PID: $new_pid)..."
    echo ""

    # 等待服务启动：超时按预加载配置取值，可通过环境变量覆盖
    if [ "$PRELOAD_COSYVOICE" = "1" ]; then
        local cv_max_wait=$START_WAIT_PRELOAD
    else
        local cv_max_wait=$START_WAIT_NO_PRELOAD
    fi
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt $cv_max_wait ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$COSYVOICE_PORT/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "      CosyVoice 服务启动成功"
                echo "========================================"
                print_success "服务状态: 运行中"
                print_info "进程PID:  $new_pid"
                print_info "服务端口: $COSYVOICE_PORT"
                print_info "健康检查: http://127.0.0.1:$COSYVOICE_PORT/health"
                print_info "日志文件: $COSYVOICE_STDOUT_FILE"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status-cosyvoice"
                echo "  查看日志: tail -f $COSYVOICE_STDOUT_FILE"
                echo "  停止服务: $0 stop-cosyvoice"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "CosyVoice 服务启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $COSYVOICE_STDOUT_FILE"
            rm -f "$COSYVOICE_PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$cv_max_wait"
    done

    echo ""
    echo ""
    print_warn "CosyVoice 服务启动超时 (${cv_max_wait}秒)"
    print_info "可能原因:"
    echo "  1. 模型加载时间较长 (CosyVoice 模型较大)"
    echo "  2. 端口被占用: $COSYVOICE_PORT"
    echo "  3. transformers4 依赖不完整"
    echo ""
    print_info "查看详细日志:"
    echo "  tail -n 100 $COSYVOICE_STDOUT_FILE"
    exit 1
}

# 停止 CosyVoice 独立服务
do_stop_cosyvoice() {
    echo "----------------------------------------"
    echo "      CosyVoice 独立服务停止"
    echo "----------------------------------------"

    local pid=""
    
    # 先尝试从 PID 文件获取 PID
    if is_cosyvoice_running; then
        pid=$(cat "$COSYVOICE_PID_FILE" 2>/dev/null)
        print_info "发现运行中的 CosyVoice 服务 (PID: $pid)"
    else
        # PID 文件不存在或进程已失效，尝试查找实际运行的进程
        pid=$(pgrep -f "$COSYVOICE_SCRIPT" 2>/dev/null | head -1)
        if [ -n "$pid" ]; then
            print_warn "PID 文件不存在，但找到运行中的 CosyVoice 进程 (PID: $pid)"
        else
            print_info "CosyVoice 服务未运行"
            # 清理残留 PID 文件
            if [ -f "$COSYVOICE_PID_FILE" ]; then
                rm -f "$COSYVOICE_PID_FILE"
            fi
            return 0
        fi
    fi

    print_step "正在停止服务..."

    # 优雅终止
    stop_pid_group "$pid"

    local count=0
    while [ $count -lt 10 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "CosyVoice 服务已停止"
            rm -f "$COSYVOICE_PID_FILE"
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done

    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    stop_pid_group_kill "$pid"
    sleep 1

    if ! kill -0 "$pid" 2>/dev/null; then
        print_success "CosyVoice 服务已强制停止"
        rm -f "$COSYVOICE_PID_FILE"
    else
        print_error "无法停止 CosyVoice 服务 (PID: $pid)"
    fi
}

# 查看 CosyVoice 服务状态
do_status_cosyvoice() {
    echo ""
    echo "========================================"
    echo "      CosyVoice 独立服务状态"
    echo "========================================"
    echo ""

    if ! is_cosyvoice_running; then
        print_warn "CosyVoice 服务未运行"
        if [ -f "$COSYVOICE_PID_FILE" ]; then
            rm -f "$COSYVOICE_PID_FILE"
        fi
        echo ""
        print_info "该服务已下架（catalog: retired），入口见 usage()；回滚请改 catalog kind"
        exit 0
    fi

    local pid=$(cat "$COSYVOICE_PID_FILE" 2>/dev/null)
    print_success "CosyVoice 服务运行中"
    print_info "进程PID:  $pid"
    print_info "服务端口: $COSYVOICE_PORT"
    echo ""

    print_step "执行健康检查..."
    local health
    health=$(curl -s "http://127.0.0.1:$COSYVOICE_PORT/health" 2>/dev/null || echo "")
    if [ -n "$health" ]; then
        print_success "健康检查通过"
        echo ""
        echo "$health" | python -m json.tool 2>/dev/null || echo "$health"
    else
        print_error "健康检查失败"
        print_info "服务进程存在但无法响应请求"
    fi
    echo ""
    print_info "日志文件: $COSYVOICE_LOG_FILE"
    print_info "查看日志: tail -f $COSYVOICE_LOG_FILE"
}


# ============ Drama 3 独立服务管理（Fish Audio Drama 3 int4，SGLang-Omni 服务化）============

is_drama3_running() {
    # 检查 supervisor（8320 常驻）是否存活；sgl-omni 本体（8321）由 supervisor 懒加载
    if [ -f "$DRAMA3_SIDECAR_PID_FILE" ]; then
        local pid=$(cat "$DRAMA3_SIDECAR_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$DRAMA3_SIDECAR_PORT")" ] && return 0
            print_warn "drama3 supervisor 进程存活 (PID: $pid) 但端口 $DRAMA3_SIDECAR_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Drama 3 懒加载监管服务（supervisor 常驻，sgl-omni 本体按需拉起）
do_start_drama3() {
    echo ""
    echo "========================================"
    echo "    Drama 3 懒加载服务启动"
    echo "========================================"
    echo ""

    # Drama 3 需要两张卡：engine ~21GB + 辅助 ~9GB；候选拉满全卡，
    # 加载时 gpu_picker 现场探测选两张真正空闲的卡
    resolve_gpu DRAMA3_GPU "Drama 3" 21000
    build_gpu_candidates DRAMA3_GPU

    if is_drama3_running; then
        local current_pid=$(cat "$DRAMA3_SIDECAR_PID_FILE" 2>/dev/null)
        print_warn "Drama 3 supervisor 已在运行中"
        print_info "当前PID: $current_pid"
        print_info "监管端口: $DRAMA3_SIDECAR_PORT（sgl-omni 本体: $DRAMA3_BODY_PORT）"
        print_info "健康检查: http://127.0.0.1:$DRAMA3_SIDECAR_PORT/health"
        exit 0
    fi

    if [ ! -d "$SGL_OMNI_DIR" ]; then
        print_error "SGLang-Omni 仓库不存在: $SGL_OMNI_DIR"
        print_info "请先部署: unzip sglang-omni.zip 并安装独立 venv（见 docs/environment-requirements.md）"
        exit 1
    fi
    [ -x "$SGL_OMNI_DIR/.venv/bin/sgl-omni" ] || { print_error "sgl-omni CLI 不存在: $SGL_OMNI_DIR/.venv/bin/sgl-omni（独立 venv 未装好）"; exit 1; }
    [ -f "$DRAMA3_MODEL_SNAPSHOT/config.json" ] || { print_error "Drama 3 权重不完整: $DRAMA3_MODEL_SNAPSHOT（缺 config.json）"; exit 1; }

    # supervisor 用主 .venv（需 backend 包做心跳注册与 gpu_picker 选卡）
    print_step "激活虚拟环境..."
    source "$VENV_PATH/bin/activate"
    print_success "虚拟环境已激活"
    _ensure_jwt_secret

    mkdir -p "$SCRIPT_DIR/logs/services"

    echo ""
    print_step "启动 drama3 supervisor..."
    print_info "监管端口: $DRAMA3_SIDECAR_PORT（sgl-omni 本体按需拉起: $DRAMA3_BODY_PORT）"
    print_info "加载策略: 懒加载（首请求冷启动 ~3-8 分钟，需两张空闲卡，空闲 ${IDLE_TIMEOUT}s 自动卸载释放两张整卡）"
    print_info "日志文件: $DRAMA3_STDOUT_FILE"
    echo ""

    cd "$SCRIPT_DIR"
    rotate_stdout_log "$DRAMA3_STDOUT_FILE"
    DRAMA3_SIDECAR_PORT="$DRAMA3_SIDECAR_PORT" \
    DRAMA3_BODY_PORT="$DRAMA3_BODY_PORT" \
    DRAMA3_MODEL_PATH="$DRAMA3_MODEL_SNAPSHOT" \
    SGL_OMNI_DIR="$SGL_OMNI_DIR" \
    DRAMA3_STDOUT="$DRAMA3_STDOUT_FILE" \
    GPU_CANDIDATES="$DRAMA3_GPU_CANDIDATES" \
    GPU_ID="$DRAMA3_GPU" \
    IDLE_TIMEOUT="$IDLE_TIMEOUT" \
    HEARTBEAT_INTERVAL="$HEARTBEAT_INTERVAL" \
    MAIN_HOST="127.0.0.1" \
    MAIN_PORT="$PORT" \
    nohup python "$DRAMA3_SIDECAR_SCRIPT" >> "$DRAMA3_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$DRAMA3_SIDECAR_PID_FILE"

    # supervisor 不加载模型，秒级就绪
    print_step "等待 supervisor 启动 (PID: $new_pid)..."
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt $START_WAIT_NO_PRELOAD ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$DRAMA3_SIDECAR_PORT/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "    Drama 3 懒加载服务启动成功"
                echo "========================================"
                print_success "supervisor 状态: 运行中"
                print_info "进程PID:  $new_pid"
                print_info "监管端口: $DRAMA3_SIDECAR_PORT"
                print_info "sgl-omni 本体: 未加载（首请求自动冷启动，约 3-8 分钟，需两张空闲卡）"
                print_info "日志文件: $DRAMA3_STDOUT_FILE"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status-drama3"
                echo "  查看日志: tail -f $DRAMA3_STDOUT_FILE"
                echo "  停止服务: $0 stop-drama3"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "drama3 supervisor 启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $DRAMA3_STDOUT_FILE"
            rm -f "$DRAMA3_SIDECAR_PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$START_WAIT_NO_PRELOAD"
    done

    echo ""
    print_warn "drama3 supervisor 启动超时 (${START_WAIT_NO_PRELOAD}秒)"
    print_info "请检查日志: tail -f $DRAMA3_STDOUT_FILE"
}

# 停止 Drama 3 懒加载服务（supervisor 停止时自动杀掉 sgl-omni 本体进程树）
do_stop_drama3() {
    echo ""
    echo "========================================"
    echo "    停止 Drama 3 懒加载服务"
    echo "========================================"
    echo ""

    local pid=""
    if [ -f "$DRAMA3_SIDECAR_PID_FILE" ]; then
        pid=$(cat "$DRAMA3_SIDECAR_PID_FILE" 2>/dev/null)
    fi
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
        pid=$(pgrep -f "drama3_service.py" 2>/dev/null | head -1)
        if [ -n "$pid" ]; then
            print_warn "PID 文件不存在，但找到运行中的 drama3 supervisor 进程 (PID: $pid)"
        else
            print_info "Drama 3 服务未运行"
            rm -f "$DRAMA3_SIDECAR_PID_FILE"
            # 兜底清理可能残留的 sgl-omni 本体进程（supervisor 已死时）
            pkill -f "sglang_omni" 2>/dev/null && print_info "已清理残留的 sgl-omni 本体进程" || true
            return 0
        fi
    fi

    print_step "正在停止服务（含 sgl-omni 本体进程树，释放两张整卡）..."
    kill "$pid" 2>/dev/null || true

    local count=0
    while [ $count -lt 30 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "Drama 3 服务已停止"
            rm -f "$DRAMA3_SIDECAR_PID_FILE"
            # sgl-omni 本体兜底清理（supervisor 正常路径已在 lifespan 里杀干净）
            pkill -f "sglang_omni" 2>/dev/null || true
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done

    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    kill -9 "$pid" 2>/dev/null || true
    pkill -9 -f "sglang_omni" 2>/dev/null || true
    pkill -9 -f "drama3_service.py" 2>/dev/null || true
    sleep 2

    rm -f "$DRAMA3_SIDECAR_PID_FILE"
    if ! kill -0 "$pid" 2>/dev/null; then
        print_success "Drama 3 服务已强制停止"
    else
        print_error "无法停止 drama3 supervisor (PID: $pid)"
    fi
}

# 查看 Drama 3 服务状态
do_status_drama3() {
    echo ""
    echo "========================================"
    echo "    Drama 3 懒加载服务状态"
    echo "========================================"
    echo ""

    if ! is_drama3_running; then
        print_warn "Drama 3 服务未运行"
        rm -f "$DRAMA3_SIDECAR_PID_FILE"
        echo ""
        print_info "启动服务:"
        echo "  $0 start-drama3"
        exit 0
    fi

    local pid=$(cat "$DRAMA3_SIDECAR_PID_FILE" 2>/dev/null)
    print_success "drama3 supervisor 运行中"
    print_info "进程PID:  $pid"
    print_info "监管端口: $DRAMA3_SIDECAR_PORT"

    # /status 反映 sgl-omni 本体加载状态（/health 仅 supervisor 存活）
    local st=$(curl -s --max-time 3 "http://127.0.0.1:$DRAMA3_SIDECAR_PORT/status" 2>/dev/null)
    if [ -n "$st" ]; then
        print_info "当前状态:"
        echo "$st" | python -m json.tool 2>/dev/null || echo "$st"
    else
        print_error "supervisor 状态查询失败"
    fi
    echo ""
    print_info "日志文件: $DRAMA3_STDOUT_FILE"
    print_info "查看日志: tail -f $DRAMA3_STDOUT_FILE"
}

# ============ Higgs TTS 3 懒加载服务管理 ============

# 检查 Higgs TTS 3 supervisor 是否运行
is_acemusic_running() {
    # 检查 supervisor（8326 常驻）是否存活；acemusic serve 本体（8327）由 supervisor 懒加载
    if [ -f "$ACEMUSIC_SIDECAR_PID_FILE" ]; then
        local pid=$(cat "$ACEMUSIC_SIDECAR_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$ACEMUSIC_SIDECAR_PORT")" ] && return 0
            print_warn "acemusic supervisor 进程存活 (PID: $pid) 但端口 $ACEMUSIC_SIDECAR_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 ACE-Music 懒加载监管服务（supervisor 常驻，acemusic serve 本体按需拉起）
do_start_acemusic() {
    echo ""
    echo "========================================"
    echo "    启动 ACE-Music 歌曲生成懒加载服务"
    echo "========================================"
    echo ""

    if is_acemusic_running; then
        print_warn "acemusic supervisor 已在运行 (端口 $ACEMUSIC_SIDECAR_PORT)"
        exit 0
    fi

    # 检查前置条件
    [ -f "$ACEMUSIC_SIDECAR_SCRIPT" ] || { print_error "服务脚本不存在: $ACEMUSIC_SIDECAR_SCRIPT"; exit 1; }
    [ -x "$ACEMUSIC_BIN" ] || { print_error "acemusic 二进制不存在或不可执行: $ACEMUSIC_BIN"; exit 1; }
    [ -f "$ACEMUSIC_MODELS/lm/config.json" ] || { print_error "ACE-Music 权重不完整: $ACEMUSIC_MODELS（缺 lm/config.json）"; exit 1; }
    [ -x "$ACEMUSIC_PYTHON" ] || { print_error "独立 venv 解释器不存在: $ACEMUSIC_PYTHON（uv sync 未完成）"; exit 1; }

    # supervisor 用主 .venv（需 backend 包做心跳注册与 gpu_picker 选卡）
    print_step "激活虚拟环境..."
    source "$VENV_PATH/bin/activate"
    print_success "虚拟环境已激活"
    _ensure_jwt_secret

    mkdir -p "$SCRIPT_DIR/logs/services"

    echo ""
    print_step "启动 acemusic supervisor..."
    print_info "监管端口: $ACEMUSIC_SIDECAR_PORT（acemusic serve 本体按需拉起: $ACEMUSIC_BODY_PORT）"
    print_info "加载策略: 懒加载（首请求冷启动 ~2-5 分钟，需一张 ≥18GB 空闲卡，空闲 ${IDLE_TIMEOUT}s 自动卸载释放整卡）"
    print_info "日志文件: $ACEMUSIC_STDOUT_FILE"
    echo ""

    cd "$SCRIPT_DIR"
    rotate_stdout_log "$ACEMUSIC_STDOUT_FILE"
    ACEMUSIC_SIDECAR_PORT="$ACEMUSIC_SIDECAR_PORT" \
    ACEMUSIC_BODY_PORT="$ACEMUSIC_BODY_PORT" \
    GPU_CANDIDATES="$ACEMUSIC_GPU_CANDIDATES" \
    GPU_ID="$ACEMUSIC_GPU" \
    IDLE_TIMEOUT="$IDLE_TIMEOUT" \
    HEARTBEAT_INTERVAL="$HEARTBEAT_INTERVAL" \
    MAIN_HOST="127.0.0.1" \
    MAIN_PORT="$PORT" \
    nohup python "$ACEMUSIC_SIDECAR_SCRIPT" >> "$ACEMUSIC_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$ACEMUSIC_SIDECAR_PID_FILE"

    print_step "等待 supervisor 启动 (PID: $new_pid)..."
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt $START_WAIT_NO_PRELOAD ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$ACEMUSIC_SIDECAR_PORT/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "    ACE-Music 懒加载服务启动成功"
                echo "========================================"
                print_success "supervisor 状态: 运行中"
                print_info "进程PID:  $new_pid"
                print_info "监管端口: $ACEMUSIC_SIDECAR_PORT"
                print_info "serve 本体: 未加载（首请求自动冷启动，需一张 ≥18GB 空闲卡）"
                print_info "日志文件: $ACEMUSIC_STDOUT_FILE"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status-acemusic"
                echo "  查看日志: tail -f $ACEMUSIC_STDOUT_FILE"
                echo "  停止服务: $0 stop-acemusic"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "acemusic supervisor 启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $ACEMUSIC_STDOUT_FILE"
            rm -f "$ACEMUSIC_SIDECAR_PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$START_WAIT_NO_PRELOAD"
    done

    echo ""
    print_warn "acemusic supervisor 启动超时 (${START_WAIT_NO_PRELOAD}秒)"
    print_info "请检查日志: tail -f $ACEMUSIC_STDOUT_FILE"
}

# 停止 ACE-Music 懒加载服务（supervisor 停止时自动杀掉 acemusic serve 本体进程树）
do_stop_acemusic() {
    echo ""
    echo "========================================"
    echo "    停止 ACE-Music 懒加载服务"
    echo "========================================"
    echo ""

    local pid=""
    if [ -f "$ACEMUSIC_SIDECAR_PID_FILE" ]; then
        pid=$(cat "$ACEMUSIC_SIDECAR_PID_FILE" 2>/dev/null)
    fi
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
        pid=$(pgrep -f "acemusic_service.py" 2>/dev/null | head -1)
        if [ -n "$pid" ]; then
            print_warn "PID 文件不存在，但找到运行中的 acemusic supervisor 进程 (PID: $pid)"
        else
            print_info "ACE-Music 服务未运行"
            rm -f "$ACEMUSIC_SIDECAR_PID_FILE"
            # 兜底清理可能残留的 serve 本体进程（supervisor 已死时）。
            # 按端口匹配（8327），不会误伤其他服务
            pkill -f "acemusic serve.*--port $ACEMUSIC_BODY_PORT" 2>/dev/null && print_info "已清理残留的 acemusic serve 本体进程" || true
            return 0
        fi
    fi

    print_step "正在停止服务（含 acemusic serve 本体进程树，释放整卡）..."
    kill "$pid" 2>/dev/null || true

    local count=0
    while [ $count -lt 30 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "ACE-Music 服务已停止"
            rm -f "$ACEMUSIC_SIDECAR_PID_FILE"
            pkill -f "acemusic serve.*--port $ACEMUSIC_BODY_PORT" 2>/dev/null || true
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done

    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    kill -9 "$pid" 2>/dev/null || true
    pkill -9 -f "acemusic serve.*--port $ACEMUSIC_BODY_PORT" 2>/dev/null || true
    pkill -9 -f "acemusic_service.py" 2>/dev/null || true
    sleep 2

    rm -f "$ACEMUSIC_SIDECAR_PID_FILE"
    if ! kill -0 "$pid" 2>/dev/null; then
        print_success "ACE-Music 服务已强制停止"
    else
        print_error "无法停止 acemusic supervisor (PID: $pid)"
    fi
}

# 查看 ACE-Music 服务状态
do_status_acemusic() {
    echo ""
    echo "========================================"
    echo "    ACE-Music 懒加载服务状态"
    echo "========================================"
    echo ""

    if ! is_acemusic_running; then
        print_warn "ACE-Music 服务未运行"
        rm -f "$ACEMUSIC_SIDECAR_PID_FILE"
        echo ""
        print_info "该服务已下架（catalog: retired），入口见 usage()；回滚请改 catalog kind"
        exit 0
    fi

    local pid=$(cat "$ACEMUSIC_SIDECAR_PID_FILE" 2>/dev/null)
    print_success "acemusic supervisor 运行中"
    print_info "进程PID:  $pid"
    print_info "监管端口: $ACEMUSIC_SIDECAR_PORT"

    # /health 反映 serve 本体加载状态
    local st=$(curl -s --max-time 3 "http://127.0.0.1:$ACEMUSIC_SIDECAR_PORT/health" 2>/dev/null)
    if [ -n "$st" ]; then
        print_info "当前状态:"
        echo "$st" | python -m json.tool 2>/dev/null || echo "$st"
    else
        print_error "supervisor 状态查询失败"
    fi
}




# ============================================================
# P5 脚本通用化（设计 §2.3）：四个通用函数 + 目录遍历。
# 目标：25 段 do_start_*/do_stop_*/do_status_* 样板（~9000 行）收敛至此。
# 切换策略：逐服务改 SUBSERVICE_LIST 分发到通用函数，验证通过后删旧函数体。
# CLI 入参不变：start-voxcpm 仍是 start_server.sh start-voxcpm。
# ============================================================

# 服务字段缓存（catalog_meta 每次起 python 进程太贵，一次会话内缓存扁平表）
_catalog_meta_cache=""
_catalog_meta_loaded=""

svc_meta() {
    # 用法: svc_meta <service_id> <field> [default]
    local sid="$1" field="$2" default="${3:-}"
    if [ -z "$_catalog_meta_loaded" ]; then
        # 评审 2567602 #4331 高危：解析失败被 2>/dev/null 吞掉且无条件置
        # _catalog_meta_loaded=1，空表被永久缓存——stop 流程静默空转、
        # restart 带病启动。失败时不缓存并显式报错。
        if [ ! -f "$SCRIPT_DIR/services/catalog.yaml" ] || [ ! -x "$SCRIPT_DIR/.venv/bin/python" ]; then
            print_error "服务目录或 venv 解释器不可用，无法读取服务元数据"
            return 1
        fi
        if ! _catalog_meta_cache=$("$SCRIPT_DIR/.venv/bin/python" -c "
import yaml
data = yaml.safe_load(open('$SCRIPT_DIR/services/catalog.yaml'))
keys = ('kind','script','python','port','sidecar_port','worker_port','preload')
for s in data.get('services', []):
    flat = {'kind': s.get('kind',''), 'script': s.get('script',''),
            'python': s.get('python') or data['defaults'].get('python',''),
            'port': s.get('port',''), 'sidecar_port': s.get('sidecar_port',''),
            'worker_port': s.get('worker_port',''),
            'preload': (s.get('gpu') or {}).get('preload', False)}
    print(s['id'] + chr(9) + chr(9).join(str(flat[k]) for k in keys))
"); then
            print_error "服务目录解析失败: $SCRIPT_DIR/services/catalog.yaml"
            return 1
        fi
        if [ -z "$_catalog_meta_cache" ]; then
            print_error "服务目录为空: $SCRIPT_DIR/services/catalog.yaml"
            return 1
        fi
        _catalog_meta_loaded=1
    fi
    local line
    line=$(printf '%s\n' "$_catalog_meta_cache" | awk -F'\t' -v sid="$sid" '$1==sid{print; exit}')
    if [ -z "$line" ]; then
        echo "$default"
        return
    fi
    case "$field" in
        kind)         printf '%s' "$line" | cut -f2 ;;
        script)       printf '%s' "$line" | cut -f3 ;;
        python)       printf '%s' "$line" | cut -f4 ;;
        port)
            # 端口优先级与 backend/core/cluster.py 一致（评审 20261221 第 4 项）：
            # 非空环境变量 <SID>_PORT > 目录声明值；空串视同未设置（shell 空串坑）。
            # 否则 HOJO_PORT=18328 覆盖运行时，脚本的健康/停止/状态仍探测目录端口，
            # 会把已启动的实例误判为超时/僵尸。
            local env_port="${sid^^}_PORT"
            if [ -n "${!env_port}" ]; then
                printf '%s' "${!env_port}"
            else
                printf '%s' "$line" | cut -f5
            fi ;;
        sidecar_port) printf '%s' "$line" | cut -f6 ;;
        worker_port)  printf '%s' "$line" | cut -f7 ;;
        preload)      printf '%s' "$line" | cut -f8 ;;
        *)            echo "$default" ;;
    esac
}

_svc_pidfile() { echo "$SCRIPT_DIR/run/$1.pid"; }
_svc_stdout()  { echo "$SCRIPT_DIR/logs/services/$1.log.stdout"; }

# 启动宽限期（秒）：进程存活但端口尚未监听时，pidfile 写入后该时限内视为
# "启动中"而非僵尸——大模型服务 import/绑定常需 10-60s，宽限期必须覆盖冷启动。
SVC_STARTUP_GRACE="${SVC_STARTUP_GRACE:-300}"

is_svc_running() {
    # 纯判定函数，无任何杀进程副作用（复检二轮阻断项 2：旧实现内嵌 kill -9，
    # status_service 等只读查询也会杀掉启动中的服务）。
    # 判定矩阵：
    #   pid 存活 + 端口监听            → 0 运行中
    #   pid 存活 + 端口未监听 + pidfile 新鲜（< 宽限期）→ 0 启动中（绝不杀）
    #   pid 存活 + 端口未监听 + pidfile 过期            → 1 疑似僵尸（清理交给
    #     启动路径的 _cleanup_before_start，本函数不动进程）
    #   pid 死亡 → 端口归属兜底：本服务监听者存在 → 0；外来占用 → 1
    local sid="$1" port pidfile pid age
    port=$(svc_meta "$sid" port)
    pidfile=$(_svc_pidfile "$sid")
    if [ -f "$pidfile" ]; then
        pid=$(cat "$pidfile" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            # 复检三轮：pidfile 的 PID 与端口监听者可能都无关（PID 复用 +
            # 外来占端口）——健康判定前先归属校验 pid 本身
            if ! pid_belongs_to_svc "$pid" "$sid"; then
                return 1   # pidfile 指向无关进程：走清理/排查路径
            fi
            if [ -n "$(get_pid_by_port "$port")" ]; then
                return 0
            fi
            age=$(( $(date +%s) - $(stat -c %Y "$pidfile" 2>/dev/null || echo 0) ))
            if [ "$age" -lt "$SVC_STARTUP_GRACE" ]; then
                return 0   # 启动窗口期：第二个 start 到达时不杀第一个实例
            fi
            return 1       # 过期仍未监听 → 疑似僵尸，由启动路径清理
        fi
    fi
    # pidfile 缺失/失效：端口兜底须归属校验——外来进程占用不算本服务运行中
    # （复检二轮：旧实现对任意监听者返回 0，外来占用让 start 误报"已在运行"
    #  且清理函数的"外来占用提示"分支永不可达）
    local pids p
    pids=$(get_pid_by_port "$port" 2>/dev/null)
    if [ -n "$pids" ]; then
        for p in $pids; do
            pid_belongs_to_svc "$p" "$sid" && return 0
        done
    fi
    return 1
}

start_service() {
    # 通用启动（supervisor/cpu 形态；sidecar/standalone 保留专用函数）
    local sid="$1"
    local kind script python port pidfile stdout preload uppercase
    kind=$(svc_meta "$sid" kind)
    script=$(svc_meta "$sid" script)
    python=$(svc_meta "$sid" python)
    port=$(svc_meta "$sid" port)
    preload=$(svc_meta "$sid" preload)
    pidfile=$(_svc_pidfile "$sid")
    stdout=$(_svc_stdout "$sid")
    uppercase=${sid^^}

    echo ""
    echo "========================================"
    echo "    启动 $sid 服务"
    echo "========================================"
    echo ""

    # 评审复检阻断项 2：清理必须在健康判定**之后**——无条件先行清理会把
    # 健康实例的 pidfile 删掉并按端口杀掉正常进程（上轮引入的回归）。
    # 先判定健康运行并直接返回；确认不是健康实例后才做启动前清理
    # （杀 pidfile 僵尸 + 清端口孤儿）。
    if is_svc_running "$sid"; then
        print_warn "$sid 已在运行 (端口 $port)"
        exit 0
    fi
    # 复检三轮：pidfile 落盘前的极小竞态窗口（首个进程已 fork、echo $! >
    # pidfile 未执行时第二个 start 判 1 直接拉起）——启动锁串行化。
    # flock 通过 fd 9 持锁到函数退出（进程级自动释放）。
    # 启动锁：run 目录可能不存在（首次部署/清理后），先 mkdir 再建锁文件
    mkdir -p "$SCRIPT_DIR/run"
    local start_lock="$SCRIPT_DIR/run/${sid}.start.lock"
    exec 9>"$start_lock"
    if ! flock -n 9; then
        print_warn "$sid 启动进行中（另一 start 持锁），本次退出"
        exit 0
    fi
    # 拿到锁后二次判定：前一个并发 start 可能已把服务拉起
    if is_svc_running "$sid"; then
        print_warn "$sid 已在运行（并发启动已完成）"
        exit 0
    fi
    _cleanup_before_start "$pidfile" "$port" "$sid"

    [ -n "$script" ] || { print_error "catalog: $sid 无 script"; exit 1; }
    [ -f "$SCRIPT_DIR/$script" ] || { print_error "脚本不存在: $script"; exit 1; }
    [ -x "$SCRIPT_DIR/$python" ] || { print_error "python 不存在: $python"; exit 1; }

    mkdir -p "$SCRIPT_DIR/logs/services" "$SCRIPT_DIR/run"
    rotate_stdout_log "$stdout"

    # 子服务 import backend.config 需要 JWT 密钥（#153 门禁）
    _ensure_jwt_secret

    # env 拼装（与旧各服务段语义一致；bash 间接展开读 ${SVC}_GPU_CANDIDATES 类变量）
    local cand_var="${uppercase}_GPU_CANDIDATES"
    local gpu_var="${uppercase}_GPU"
    local cand_val="${!cand_var:-0,1,2,3,4,5,6,7}"
    local gpu_val="${!gpu_var:-auto}"
    local wait_secs="$START_WAIT_NO_PRELOAD"
    [ "$preload" = "True" ] && wait_secs="$START_WAIT_PRELOAD"

    print_step "启动 $sid（端口 $port）..."
    print_info "PID 文件: $pidfile"
    print_info "日志文件: $stdout"

    cd "$SCRIPT_DIR"
    # PRELOAD_<SVC> 变量名须预展开（env 前缀行内不能做变量名展开）
    local preload_var="PRELOAD_${uppercase}"
    local preload_val=0
    [ "$preload" = "True" ] && preload_val=1
    export "$preload_var"="$preload_val"
    CUDA_VISIBLE_DEVICES="$cand_val" \
    GPU_CANDIDATES="$cand_val" \
    GPU_ID="$gpu_val" \
    MAIN_HOST="127.0.0.1" \
    MAIN_PORT="$PORT" \
    MAIN_SCHEME="https" \
    HEARTBEAT_INTERVAL="$HEARTBEAT_INTERVAL" \
    IDLE_TIMEOUT="$IDLE_TIMEOUT" \
    VERSTTS_JWT_SECRET_KEY="$VERSTTS_JWT_SECRET_KEY" \
    # 9>&- 显式关闭启动锁 fd：否则服务进程继承 fd 9，主脚本退出后锁仍被
    # 服务持有，后续 restart/start 永远拿不到锁误报"启动进行中"
    nohup "$SCRIPT_DIR/$python" "$SCRIPT_DIR/$script" >> "$stdout" 2>&1 9>&- &
    local new_pid=$!
    echo "$new_pid" > "$pidfile"

    print_step "等待启动 (PID $new_pid)..."
    local count=0 spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt "$wait_secs" ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$port/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                print_success "$sid 启动成功（端口 $port）"
                exit 0
            fi
        else
            echo ""
            print_error "$sid 启动失败 - 进程已退出"
            print_info "查看错误日志: tail -n 50 $stdout"
            rm -f "$pidfile"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$wait_secs"
    done
    echo ""
    print_warn "$sid 启动超时 (${wait_secs}秒)"
    print_info "请检查日志: tail -f $stdout"
}

stop_service() {
    # 通用停止: PID 文件 → 端口反查 → 优雅 kill → 超时 kill -9
    local sid="$1"
    echo ""
    echo "========================================"
    echo "    停止 $sid 服务"
    echo "========================================"
    echo ""
    local port pidfile pid
    port=$(svc_meta "$sid" port)
    if [ -z "$port" ]; then
        print_error "$sid 无端口声明（catalog 缺 port 字段），无法定位进程"
        return 1
    fi
    pidfile=$(_svc_pidfile "$sid")
    pid=""
    [ -f "$pidfile" ] && pid=$(cat "$pidfile" 2>/dev/null)
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
        pid=$(get_pid_by_port "$port" 2>/dev/null)
    fi
    if [ -z "$pid" ]; then
        print_info "$sid 未运行"
        rm -f "$pidfile"
        return 0
    fi
    print_step "停止 $sid (PID $pid)..."
    # 评审 2567602 #4485 高危：get_pid_by_port 返回空格分隔的多 PID 列表，
    # 整体交给 kill 会报参数错误（被 || true 吞掉）→ 一个没杀却报已停止。
    # 逐个 PID 处理。
    for p in $pid; do
        kill "$p" 2>/dev/null || true
    done
    local count=0
    while [ $count -lt 15 ]; do
        local alive=0
        for p in $pid; do
            kill -0 "$p" 2>/dev/null && alive=1
        done
        if [ "$alive" -eq 0 ]; then
            echo ""
            print_success "$sid 已停止"
            rm -f "$pidfile"
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done
    echo ""
    print_warn "优雅终止超时，强制停止..."
    for p in $pid; do
        kill -9 "$p" 2>/dev/null || true
    done
    pkill -9 -f "services/${sid}_service.py" 2>/dev/null || true
    sleep 1
    rm -f "$pidfile"
    # 评审 2567602 #4512 建议：强杀后校验端口是否真正释放，不再无条件报成功
    if [ -n "$(get_pid_by_port "$port" 2>/dev/null)" ]; then
        print_error "$sid 端口 $port 仍被占用，停止失败"
        return 1
    fi
    print_success "$sid 已强制停止"
}

status_service() {
    # 通用状态: 存活 + /health JSON
    local sid="$1"
    echo ""
    echo "========================================"
    echo "    $sid 服务状态"
    echo "========================================"
    echo ""
    local port pid
    port=$(svc_meta "$sid" port)
    if ! is_svc_running "$sid"; then
        print_warn "$sid 未运行"
        exit 0
    fi
    pid=$(cat "$(_svc_pidfile "$sid")" 2>/dev/null)
    print_success "$sid 运行中"
    print_info "进程PID:  $pid"
    print_info "服务端口: $port"
    local st
    st=$(curl -s --max-time 3 "http://127.0.0.1:$port/health" 2>/dev/null)
    if [ -n "$st" ]; then
        print_info "当前状态:"
        echo "$st" | python3 -m json.tool 2>/dev/null || echo "$st"
    else
        print_error "状态查询失败"
    fi
    echo ""
    print_info "日志文件: $(_svc_stdout "$sid")"
}

# 通用适配层：分发循环命中这些函数时走通用实现
# （sidecar/standalone/特殊服务继续走原专用函数，逐服务迁移）
do_start_generic()   { start_service "$1"; }
do_stop_generic()    { stop_service "$1"; }
do_status_generic()  { status_service "$1"; }

is_higgs_running() {
    # 检查 supervisor（8324 常驻）是否存活；sgl-omni 本体（8325）由 supervisor 懒加载
    if [ -f "$HIGGS_SIDECAR_PID_FILE" ]; then
        local pid=$(cat "$HIGGS_SIDECAR_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$HIGGS_SIDECAR_PORT")" ] && return 0
            print_warn "higgs supervisor 进程存活 (PID: $pid) 但端口 $HIGGS_SIDECAR_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Higgs TTS 3 懒加载监管服务（supervisor 常驻，sgl-omni 本体按需拉起）
do_start_higgs() {
    echo ""
    echo "========================================"
    echo "    Higgs TTS 3 懒加载服务启动"
    echo "========================================"
    echo ""

    # Higgs TTS 3 单卡 ~21GB；候选拉满全卡，加载时 gpu_picker 现场探测选一张空闲卡
    resolve_gpu HIGGS_GPU "Higgs TTS 3" 21000
    build_gpu_candidates HIGGS_GPU

    if is_higgs_running; then
        local current_pid=$(cat "$HIGGS_SIDECAR_PID_FILE" 2>/dev/null)
        print_warn "Higgs TTS 3 supervisor 已在运行中"
        print_info "当前PID: $current_pid"
        print_info "监管端口: $HIGGS_SIDECAR_PORT（sgl-omni 本体: $HIGGS_BODY_PORT）"
        print_info "健康检查: http://127.0.0.1:$HIGGS_SIDECAR_PORT/health"
        exit 0
    fi

    if [ ! -d "$SGL_OMNI_DIR" ]; then
        print_error "SGLang-Omni 仓库不存在: $SGL_OMNI_DIR"
        print_info "请先部署: unzip sglang-omni.zip 并安装独立 venv（见 docs/environment-requirements.md）"
        exit 1
    fi
    [ -x "$SGL_OMNI_DIR/.venv/bin/sgl-omni" ] || { print_error "sgl-omni CLI 不存在: $SGL_OMNI_DIR/.venv/bin/sgl-omni（独立 venv 未装好）"; exit 1; }
    [ -f "$HIGGS_MODEL_PATH/config.json" ] || { print_error "Higgs TTS 3 权重不完整: $HIGGS_MODEL_PATH（缺 config.json）"; exit 1; }

    # supervisor 用主 .venv（需 backend 包做心跳注册与 gpu_picker 选卡）
    print_step "激活虚拟环境..."
    source "$VENV_PATH/bin/activate"
    print_success "虚拟环境已激活"
    _ensure_jwt_secret

    mkdir -p "$SCRIPT_DIR/logs/services"

    echo ""
    print_step "启动 higgs supervisor..."
    print_info "监管端口: $HIGGS_SIDECAR_PORT（sgl-omni 本体按需拉起: $HIGGS_BODY_PORT）"
    print_info "加载策略: 懒加载（首请求冷启动首次 ~13 分钟/缓存后 ~2 分钟，需一张 ≥21GB 空闲卡，空闲 ${IDLE_TIMEOUT}s 自动卸载释放整卡）"
    print_info "日志文件: $HIGGS_STDOUT_FILE"
    echo ""

    cd "$SCRIPT_DIR"
    rotate_stdout_log "$HIGGS_STDOUT_FILE"
    HIGGS_SIDECAR_PORT="$HIGGS_SIDECAR_PORT" \
    HIGGS_BODY_PORT="$HIGGS_BODY_PORT" \
    HIGGS_MODEL_PATH="$HIGGS_MODEL_PATH" \
    SGL_OMNI_DIR="$SGL_OMNI_DIR" \
    HIGGS_STDOUT="$HIGGS_STDOUT_FILE" \
    HIGGS_LOAD_TIMEOUT="$HIGGS_LOAD_TIMEOUT" \
    GPU_CANDIDATES="$HIGGS_GPU_CANDIDATES" \
    GPU_ID="$HIGGS_GPU" \
    IDLE_TIMEOUT="$IDLE_TIMEOUT" \
    HEARTBEAT_INTERVAL="$HEARTBEAT_INTERVAL" \
    MAIN_HOST="127.0.0.1" \
    MAIN_PORT="$PORT" \
    nohup python "$HIGGS_SIDECAR_SCRIPT" >> "$HIGGS_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$HIGGS_SIDECAR_PID_FILE"

    # supervisor 不加载模型，秒级就绪
    print_step "等待 supervisor 启动 (PID: $new_pid)..."
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt $START_WAIT_NO_PRELOAD ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$HIGGS_SIDECAR_PORT/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "    Higgs TTS 3 懒加载服务启动成功"
                echo "========================================"
                print_success "supervisor 状态: 运行中"
                print_info "进程PID:  $new_pid"
                print_info "监管端口: $HIGGS_SIDECAR_PORT"
                print_info "sgl-omni 本体: 未加载（首请求自动冷启动，首次 ~13 分钟/缓存后 ~2 分钟，需一张 ≥21GB 空闲卡）"
                print_info "日志文件: $HIGGS_STDOUT_FILE"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status-higgs"
                echo "  查看日志: tail -f $HIGGS_STDOUT_FILE"
                echo "  停止服务: $0 stop-higgs"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "higgs supervisor 启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $HIGGS_STDOUT_FILE"
            rm -f "$HIGGS_SIDECAR_PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$START_WAIT_NO_PRELOAD"
    done

    echo ""
    print_warn "higgs supervisor 启动超时 (${START_WAIT_NO_PRELOAD}秒)"
    print_info "请检查日志: tail -f $HIGGS_STDOUT_FILE"
}

# 停止 Higgs TTS 3 懒加载服务（supervisor 停止时自动杀掉 sgl-omni 本体进程树）
do_stop_higgs() {
    echo ""
    echo "========================================"
    echo "    停止 Higgs TTS 3 懒加载服务"
    echo "========================================"
    echo ""

    local pid=""
    if [ -f "$HIGGS_SIDECAR_PID_FILE" ]; then
        pid=$(cat "$HIGGS_SIDECAR_PID_FILE" 2>/dev/null)
    fi
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
        pid=$(pgrep -f "higgs_tts3_service.py" 2>/dev/null | head -1)
        if [ -n "$pid" ]; then
            print_warn "PID 文件不存在，但找到运行中的 higgs supervisor 进程 (PID: $pid)"
        else
            print_info "Higgs TTS 3 服务未运行"
            rm -f "$HIGGS_SIDECAR_PID_FILE"
            # 兜底清理可能残留的 sgl-omni 本体进程（supervisor 已死时）。
            # 只杀 Higgs 的（按模型路径匹配），不能 pkill 'sglang_omni' ——会误杀 drama3 的本体
            pkill -f "sgl-omni serve.*higgs-tts-3-4b-sgl" 2>/dev/null && print_info "已清理残留的 Higgs sgl-omni 本体进程" || true
            return 0
        fi
    fi

    print_step "正在停止服务（含 sgl-omni 本体进程树，释放整卡）..."
    kill "$pid" 2>/dev/null || true

    local count=0
    while [ $count -lt 30 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "Higgs TTS 3 服务已停止"
            rm -f "$HIGGS_SIDECAR_PID_FILE"
            # sgl-omni 本体兜底清理（supervisor 正常路径已在 lifespan 里杀干净）。
            # 只杀 Higgs 的（按模型路径匹配），不能 pkill 'sglang_omni' ——会误杀 drama3 的本体
            pkill -f "sgl-omni serve.*higgs-tts-3-4b-sgl" 2>/dev/null || true
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done

    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    kill -9 "$pid" 2>/dev/null || true
    pkill -9 -f "sgl-omni serve.*higgs-tts-3-4b-sgl" 2>/dev/null || true
    pkill -9 -f "higgs_tts3_service.py" 2>/dev/null || true
    sleep 2

    rm -f "$HIGGS_SIDECAR_PID_FILE"
    if ! kill -0 "$pid" 2>/dev/null; then
        print_success "Higgs TTS 3 服务已强制停止"
    else
        print_error "无法停止 higgs supervisor (PID: $pid)"
    fi
}

# 查看 Higgs TTS 3 服务状态
do_status_higgs() {
    echo ""
    echo "========================================"
    echo "    Higgs TTS 3 懒加载服务状态"
    echo "========================================"
    echo ""

    if ! is_higgs_running; then
        print_warn "Higgs TTS 3 服务未运行"
        rm -f "$HIGGS_SIDECAR_PID_FILE"
        echo ""
        print_info "启动服务:"
        echo "  $0 start-higgs"
        exit 0
    fi

    local pid=$(cat "$HIGGS_SIDECAR_PID_FILE" 2>/dev/null)
    print_success "higgs supervisor 运行中"
    print_info "进程PID:  $pid"
    print_info "监管端口: $HIGGS_SIDECAR_PORT"

    # /status 反映 sgl-omni 本体加载状态（/health 仅 supervisor 存活）
    local st=$(curl -s --max-time 3 "http://127.0.0.1:$HIGGS_SIDECAR_PORT/status" 2>/dev/null)
    if [ -n "$st" ]; then
        print_info "当前状态:"
        echo "$st" | python -m json.tool 2>/dev/null || echo "$st"
    else
        print_error "supervisor 状态查询失败"
    fi
    echo ""
    print_info "日志文件: $HIGGS_STDOUT_FILE"
    print_info "查看日志: tail -f $HIGGS_STDOUT_FILE"
}

# ============ VoxCPM 独立服务管理 ============

# 检查 VoxCPM 服务是否运行
is_voxcpm_running() {
    if [ -f "$VOXCPM_PID_FILE" ]; then
        local pid=$(cat "$VOXCPM_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$VOXCPM_PORT")" ] && return 0
            print_warn "VoxCPM 进程存活 (PID: $pid) 但端口 $VOXCPM_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 VoxCPM 独立服务


# 查看 VoxCPM 服务状态


# ============ dots.tts 独立服务管理 ============

# 检查 dots.tts 服务是否运行
is_dotstts_running() {
    if [ -f "$DOTSTTS_PID_FILE" ]; then
        local pid=$(cat "$DOTSTTS_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$DOTSTTS_PORT")" ] && return 0
            print_warn "dots.tts 进程存活 (PID: $pid) 但端口 $DOTSTTS_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 dots.tts 独立服务


# 查看 dots.tts 服务状态


# ============ Qwen3-TTS 独立服务管理 ============

# 检查 Qwen3-TTS 服务是否运行
is_qwen3tts_running() {
    if [ -f "$QWEN3TTS_PID_FILE" ]; then
        local pid=$(cat "$QWEN3TTS_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$QWEN3TTS_PORT")" ] && return 0
            print_warn "Qwen3-TTS 进程存活 (PID: $pid) 但端口 $QWEN3TTS_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Qwen3-TTS 独立服务
do_start_qwen3tts() {
    echo ""
    echo "========================================"
    echo "      Qwen3-TTS 独立服务启动"
    echo "========================================"
    echo ""

    resolve_gpu QWEN3TTS_GPU "Qwen3-TTS" 3500
    build_gpu_candidates QWEN3TTS_GPU

    # 检查是否已在运行
    if is_qwen3tts_running; then
        local current_pid=$(cat "$QWEN3TTS_PID_FILE" 2>/dev/null)
        print_warn "Qwen3-TTS 服务已在运行中"
        print_info "当前PID: $current_pid"
        print_info "服务端口: $QWEN3TTS_PORT"
        print_info "健康检查: http://127.0.0.1:$QWEN3TTS_PORT/health"
        exit 0
    fi

    # 检查服务脚本是否存在
    if [ ! -f "$QWEN3TTS_SCRIPT" ]; then
        print_error "Qwen3-TTS 服务脚本不存在: $QWEN3TTS_SCRIPT"
        exit 1
    fi

    print_step "激活虚拟环境..."
    source "$VENV_PATH/bin/activate"
    print_success "虚拟环境已激活"

    # 子服务 import backend.config 需要 JWT 密钥，缺密钥会启动即退出（#153）
    _ensure_jwt_secret

    # 加载离线模式环境变量
    if [ "$OFFLINE_MODE" = true ] && [ -f "$ENV_FILE" ]; then
        print_step "加载离线模式环境变量..."
        source "$ENV_FILE"
        print_success "离线模式已启用"
    fi

    # 导出环境变量供 Qwen3-TTS 服务使用
    export QWEN3TTS_HOST
    export QWEN3TTS_PORT
    export TRANSFORMERS_OFFLINE
    export HF_HUB_OFFLINE
    export HF_HOME
    export HUGGINGFACE_HUB_CACHE
    export TRANSFORMERS_CACHE
    export PRELOAD_QWEN3TTS
    export IDLE_TIMEOUT
    export HEARTBEAT_INTERVAL
    export MAIN_HOST="127.0.0.1"
    export MAIN_PORT="$PORT"

    mkdir -p "$SCRIPT_DIR/logs/main" "$SCRIPT_DIR/logs/services"

    print_info "Python 版本: $(python --version 2>&1)"
    echo ""
    print_step "启动 Qwen3-TTS 独立服务..."
    print_info "服务端口: $QWEN3TTS_PORT"
    print_info "GPU设备: $QWEN3TTS_GPU（懒加载时由 gpu_picker 动态选卡）"
    print_info "日志文件: $QWEN3TTS_STDOUT_FILE"
    echo ""

    # 后台启动
    cd "$SCRIPT_DIR"
    rotate_stdout_log "$QWEN3TTS_STDOUT_FILE"
    CUDA_VISIBLE_DEVICES="$QWEN3TTS_GPU_CANDIDATES" GPU_CANDIDATES="$QWEN3TTS_GPU_CANDIDATES" GPU_ID="$QWEN3TTS_GPU" nohup python "$QWEN3TTS_SCRIPT" >> "$QWEN3TTS_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$QWEN3TTS_PID_FILE"

    print_step "等待服务启动 (PID: $new_pid)..."
    echo ""

    # 等待服务启动：超时按预加载配置取值
    if [ "$PRELOAD_QWEN3TTS" = "1" ]; then
        local max_wait=$START_WAIT_PRELOAD
    else
        local max_wait=$START_WAIT_NO_PRELOAD
    fi
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt $max_wait ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$QWEN3TTS_PORT/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "      Qwen3-TTS 服务启动成功"
                echo "========================================"
                print_success "服务状态: 运行中"
                print_info "进程PID:  $new_pid"
                print_info "服务端口: $QWEN3TTS_PORT"
                print_info "健康检查: http://127.0.0.1:$QWEN3TTS_PORT/health"
                print_info "日志文件: $QWEN3TTS_STDOUT_FILE"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status-qwen3tts"
                echo "  查看日志: tail -f $QWEN3TTS_STDOUT_FILE"
                echo "  停止服务: $0 stop-qwen3tts"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "Qwen3-TTS 服务启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $QWEN3TTS_STDOUT_FILE"
            rm -f "$QWEN3TTS_PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$max_wait"
    done

    echo ""
    echo ""
    print_warn "Qwen3-TTS 服务启动超时 (${max_wait}秒)"
    print_info "可能原因:"
    echo "  1. 依赖导入时间较长"
    echo "  2. 端口被占用: $QWEN3TTS_PORT"
    echo ""
    print_info "查看详细日志:"
    echo "  tail -n 100 $QWEN3TTS_STDOUT_FILE"
    exit 1
}

do_stop_qwen3tts() {
    echo "----------------------------------------"
    echo "      Qwen3-TTS 独立服务停止"
    echo "----------------------------------------"

    local pid=""

    if is_qwen3tts_running; then
        pid=$(cat "$QWEN3TTS_PID_FILE" 2>/dev/null)
        print_info "发现运行中的 Qwen3-TTS 服务 (PID: $pid)"
    else
        pid=$(pgrep -f "$QWEN3TTS_SCRIPT" 2>/dev/null | head -1)
        if [ -n "$pid" ]; then
            print_warn "PID 文件不存在，但找到运行中的 Qwen3-TTS 进程 (PID: $pid)"
        else
            print_info "Qwen3-TTS 服务未运行"
            if [ -f "$QWEN3TTS_PID_FILE" ]; then
                rm -f "$QWEN3TTS_PID_FILE"
            fi
            return 0
        fi
    fi

    print_step "正在停止服务..."

    stop_pid_group "$pid"

    local count=0
    while [ $count -lt 10 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "Qwen3-TTS 服务已停止"
            rm -f "$QWEN3TTS_PID_FILE"
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done

    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    stop_pid_group_kill "$pid"
    sleep 1

    if ! kill -0 "$pid" 2>/dev/null; then
        print_success "Qwen3-TTS 服务已强制停止"
        rm -f "$QWEN3TTS_PID_FILE"
    else
        print_error "无法停止 Qwen3-TTS 服务 (PID: $pid)"
    fi
}

# 查看 Qwen3-TTS 服务状态
do_status_qwen3tts() {
    echo ""
    echo "========================================"
    echo "      Qwen3-TTS 独立服务状态"
    echo "========================================"
    echo ""

    if ! is_qwen3tts_running; then
        print_warn "Qwen3-TTS 服务未运行"
        if [ -f "$QWEN3TTS_PID_FILE" ]; then
            rm -f "$QWEN3TTS_PID_FILE"
        fi
        echo ""
        print_info "该服务已下架（catalog: retired），入口见 usage()；回滚请改 catalog kind"
        exit 0
    fi

    local pid=$(cat "$QWEN3TTS_PID_FILE" 2>/dev/null)
    print_success "Qwen3-TTS 服务运行中"
    print_info "进程PID:  $pid"
    print_info "服务端口: $QWEN3TTS_PORT"
    echo ""

    print_step "执行健康检查..."
    local health
    health=$(curl -s "http://127.0.0.1:$QWEN3TTS_PORT/health" 2>/dev/null || echo "")
    if [ -n "$health" ]; then
        print_success "健康检查通过"
        echo ""
        echo "$health" | python -m json.tool 2>/dev/null || echo "$health"
    else
        print_error "健康检查失败"
        print_info "服务进程存在但无法响应请求"
    fi
    echo ""
    print_info "日志文件: $QWEN3TTS_LOG_FILE"
    print_info "查看日志: tail -f $QWEN3TTS_LOG_FILE"
}


# ============ IndexTTS 独立服务管理 ============

# 检查 IndexTTS 服务是否运行
is_indextts_running() {
    if [ -f "$INDEXTTS_PID_FILE" ]; then
        local pid=$(cat "$INDEXTTS_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$INDEXTTS_PORT")" ] && return 0
            print_warn "IndexTTS 进程存活 (PID: $pid) 但端口 $INDEXTTS_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 IndexTTS 独立服务


# 查看 IndexTTS 服务状态

# ============ PilotTTS 独立服务管理 ============

# 检查 PilotTTS 服务是否运行
is_pilottts_running() {
    if [ -f "$PILOTTS_PID_FILE" ]; then
        local pid=$(cat "$PILOTTS_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$PILOTTS_PORT")" ] && return 0
            print_warn "PilotTTS 进程存活 (PID: $pid) 但端口 $PILOTTS_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 PilotTTS 独立服务

# 停止 PilotTTS 独立服务

# 查看 PilotTTS 服务状态

# ============ GPT-SoVITS 独立服务管理 ============

# 检查 GPT-SoVITS 服务是否在运行
is_gptsovits_running() {
    if [ -f "$GPTSOVITS_PID_FILE" ]; then
        local pid=$(cat "$GPTSOVITS_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$GPTSOVITS_PORT")" ] && return 0
            print_warn "GPT-SoVITS 进程存活 (PID: $pid) 但端口 $GPTSOVITS_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 GPT-SoVITS 独立服务

# 停止 GPT-SoVITS 独立服务

# 查看 GPT-SoVITS 服务状态

# ============ Fish-Speech 独立服务管理 ============

# 检查 Fish-Speech 服务是否在运行
is_fishspeech_running() {
    if [ -f "$FISHSPEECH_PID_FILE" ]; then
        local pid=$(cat "$FISHSPEECH_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$FISHSPEECH_PORT")" ] && return 0
            print_warn "Fish-Speech 进程存活 (PID: $pid) 但端口 $FISHSPEECH_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Fish-Speech 独立服务

# 停止 Fish-Speech 独立服务

# 查看 Fish-Speech 服务状态

# ============ FireRedTTS3 独立服务 ============

is_fireredtts3_running() {
    if [ -f "$FIREREDTTS3_PID_FILE" ]; then
        local pid=$(cat "$FIREREDTTS3_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$FIREREDTTS3_PORT")" ] && return 0
            print_warn "FireRedTTS3 进程存活 (PID: $pid) 但端口 $FIREREDTTS3_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 FireRedTTS3 独立服务
do_start_fireredtts3() {
    echo ""
    echo "========================================"
    echo "      FireRedTTS3 独立服务启动"
    echo "========================================"
    echo ""

    resolve_gpu FIREREDTTS3_GPU "FireRedTTS3" 12000
    build_gpu_candidates FIREREDTTS3_GPU

    if is_fireredtts3_running; then
        local current_pid=$(cat "$FIREREDTTS3_PID_FILE" 2>/dev/null)
        print_warn "FireRedTTS3 服务已在运行中"
        print_info "当前PID: $current_pid"
        print_info "服务端口: $FIREREDTTS3_PORT"
        print_info "健康检查: http://127.0.0.1:$FIREREDTTS3_PORT/health"
        exit 0
    fi

    if [ ! -f "$FIREREDTTS3_SCRIPT" ]; then
        print_error "FireRedTTS3 服务脚本不存在: $FIREREDTTS3_SCRIPT"
        exit 1
    fi

    # 检查 transformers5 目录（FireRedTTS3 与 OmniVoice 同样使用 transformers 5.x）
    if [ ! -d "$SCRIPT_DIR/lib/transformers5" ]; then
        print_error "transformers5 目录不存在: $SCRIPT_DIR/lib/transformers5"
        print_info "请先安装: pip install --target $SCRIPT_DIR/lib/transformers5 'transformers>=5.3.0'"
        exit 1
    fi

    # 检查模型文件（需全部子模型齐备才允许启动：运行时才懒加载按需切换 Base/Instruct，
    # 但二者及其共享依赖在启动期必须全部就绪，缺失任一即拒绝启动）
    print_step "检查 FireRedTTS3 模型文件..."
    local _fr3_models_dir="${MODELS_DIR:-$SCRIPT_DIR/models}"
    [ "${_fr3_models_dir:0:1}" != "/" ] && _fr3_models_dir="$SCRIPT_DIR/$_fr3_models_dir"
    local _fr3_dir="$_fr3_models_dir/fireredtts"
    local _fr3_missing=0
    [ -f "$_fr3_dir/redae/config.json" ] && [ -f "$_fr3_dir/redae/model.safetensors" ] || { print_warn "缺失: $_fr3_dir/redae/ (RedAE，Base/Instruct 共享)"; _fr3_missing=1; }
    [ -f "$_fr3_dir/text_tokenizer/tokenizer.json" ] && [ -f "$_fr3_dir/text_tokenizer/vocab.json" ] || { print_warn "缺失: $_fr3_dir/text_tokenizer/ (文本分词器，Base/Instruct 共享)"; _fr3_missing=1; }
    [ -f "$_fr3_dir/fireredtts3_base/config.json" ] && [ -f "$_fr3_dir/fireredtts3_base/model.safetensors" ] || { print_warn "缺失: $_fr3_dir/fireredtts3_base/ (Base 克隆模型)"; _fr3_missing=1; }
    [ -f "$_fr3_dir/campp/campplus_voxceleb.bin" ] || { print_warn "缺失: $_fr3_dir/campp/campplus_voxceleb.bin (说话人提取，Base 克隆需要)"; _fr3_missing=1; }
    [ -f "$_fr3_dir/fireredtts3_instruct/config.json" ] && [ -f "$_fr3_dir/fireredtts3_instruct/model.safetensors" ] || { print_warn "缺失: $_fr3_dir/fireredtts3_instruct/ (Instruct 编辑模型)"; _fr3_missing=1; }
    if [ "$_fr3_missing" = "1" ]; then
        print_error "FireRedTTS3 模型文件不完整，启动需要全部子模型齐备（Base 克隆 + Instruct 编辑及其共享依赖）"
        print_info "模型目录: $_fr3_dir"
        exit 1
    fi
    print_success "FireRedTTS3 模型完整 (Base 克隆 + Instruct 编辑)"

    print_step "激活虚拟环境..."
    source "$VENV_PATH/bin/activate"
    print_success "虚拟环境已激活"

    # 子服务 import backend.config 需要 JWT 密钥，缺密钥会启动即退出（#153）
    _ensure_jwt_secret

    if [ "$OFFLINE_MODE" = true ] && [ -f "$ENV_FILE" ]; then
        print_step "加载离线模式环境变量..."
        source "$ENV_FILE"
        print_success "离线模式已启用"
    fi

    export FIREREDTTS3_HOST
    export FIREREDTTS3_PORT
    export SEEDVC_HOST
    export SEEDVC_PORT
    export MEANVC_HOST
    export MEANVC_PORT
    export TRANSFORMERS_OFFLINE
    export HF_HUB_OFFLINE
    export HF_HOME
    export HUGGINGFACE_HUB_CACHE
    export TRANSFORMERS_CACHE
    export PRELOAD_FIREREDTTS3
    export IDLE_TIMEOUT
    export HEARTBEAT_INTERVAL
    export MAIN_HOST="127.0.0.1"
    export MAIN_PORT="$PORT"

    mkdir -p "$SCRIPT_DIR/logs/main" "$SCRIPT_DIR/logs/services"

    print_info "Python 版本: $(python --version 2>&1)"
    echo ""
    print_step "启动 FireRedTTS3 独立服务..."
    print_info "服务端口: $FIREREDTTS3_PORT"
    print_info "GPU设备: $FIREREDTTS3_GPU"
    # 实际 stdout/stderr 输出文件（nohup 重定向目标），日志指引统一指向该文件
    print_info "日志文件: $FIREREDTTS3_STDOUT_FILE"
    print_info "加载策略: 懒加载 + 按需切换 Base/Instruct (单卡 ~10GB)"
    echo ""

    cd "$SCRIPT_DIR"
    rotate_stdout_log "$FIREREDTTS3_STDOUT_FILE"
    CUDA_VISIBLE_DEVICES="$FIREREDTTS3_GPU_CANDIDATES" GPU_CANDIDATES="$FIREREDTTS3_GPU_CANDIDATES" GPU_ID="$FIREREDTTS3_GPU" nohup python "$FIREREDTTS3_SCRIPT" >> "$FIREREDTTS3_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$FIREREDTTS3_PID_FILE"

    print_step "等待服务启动 (PID: $new_pid)..."
    echo ""

    # 懒加载：默认不预加载模型，导入 + uvicorn 启动即可就绪
    if [ "$PRELOAD_FIREREDTTS3" = "1" ]; then
        local fr3_max_wait=$START_WAIT_PRELOAD
    else
        local fr3_max_wait=$START_WAIT_NO_PRELOAD
    fi
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt $fr3_max_wait ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$FIREREDTTS3_PORT/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "      FireRedTTS3 服务启动成功"
                echo "========================================"
                print_success "服务状态: 运行中"
                print_info "进程PID:  $new_pid"
                print_info "服务端口: $FIREREDTTS3_PORT"
                print_info "健康检查: http://127.0.0.1:$FIREREDTTS3_PORT/health"
                print_info "日志文件: $FIREREDTTS3_STDOUT_FILE"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status-fireredtts3"
                echo "  查看日志: tail -f $FIREREDTTS3_STDOUT_FILE"
                echo "  停止服务: $0 stop-fireredtts3"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "FireRedTTS3 服务启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $FIREREDTTS3_STDOUT_FILE"
            rm -f "$FIREREDTTS3_PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$fr3_max_wait"
    done

    echo ""
    print_warn "FireRedTTS3 服务启动超时 (${fr3_max_wait}秒)"
    print_info "服务可能仍在初始化，请检查日志: tail -f $FIREREDTTS3_STDOUT_FILE"
}

# 停止 FireRedTTS3 独立服务
do_stop_fireredtts3() {
    echo "----------------------------------------"
    echo "      FireRedTTS3 独立服务停止"
    echo "----------------------------------------"

    local pid=""

    if is_fireredtts3_running; then
        pid=$(cat "$FIREREDTTS3_PID_FILE" 2>/dev/null)
        print_info "发现运行中的 FireRedTTS3 服务 (PID: $pid)"
    else
        pid=$(pgrep -f "$FIREREDTTS3_SCRIPT" 2>/dev/null | head -1)
        if [ -n "$pid" ]; then
            print_warn "PID 文件不存在，但找到运行中的 FireRedTTS3 进程 (PID: $pid)"
        else
            print_info "FireRedTTS3 服务未运行"
            if [ -f "$FIREREDTTS3_PID_FILE" ]; then
                rm -f "$FIREREDTTS3_PID_FILE"
            fi
            return 0
        fi
    fi

    print_step "正在停止服务..."
    stop_pid_group "$pid"

    local count=0
    while [ $count -lt 10 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "FireRedTTS3 服务已停止"
            rm -f "$FIREREDTTS3_PID_FILE"
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done

    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    stop_pid_group_kill "$pid"
    sleep 1

    if ! kill -0 "$pid" 2>/dev/null; then
        print_success "FireRedTTS3 服务已强制停止"
        rm -f "$FIREREDTTS3_PID_FILE"
    else
        print_error "无法停止 FireRedTTS3 服务 (PID: $pid)"
    fi
}

# 查看 FireRedTTS3 服务状态
do_status_fireredtts3() {
    echo ""
    echo "========================================"
    echo "      FireRedTTS3 独立服务状态"
    echo "========================================"
    echo ""

    if ! is_fireredtts3_running; then
        print_warn "FireRedTTS3 服务未运行"
        if [ -f "$FIREREDTTS3_PID_FILE" ]; then
            rm -f "$FIREREDTTS3_PID_FILE"
        fi
        echo ""
        print_info "该服务已下架（catalog: retired），入口见 usage()；回滚请改 catalog kind"
        exit 0
    fi

    local pid=$(cat "$FIREREDTTS3_PID_FILE" 2>/dev/null)
    print_success "FireRedTTS3 服务运行中"
    print_info "进程PID:  $pid"
    print_info "服务端口: $FIREREDTTS3_PORT"
    echo ""

    local health=$(curl -s "http://127.0.0.1:$FIREREDTTS3_PORT/health" 2>/dev/null)
    if [ -n "$health" ]; then
        print_success "健康检查通过"
        echo ""
        echo "$health" | python -m json.tool 2>/dev/null || echo "$health"
    else
        print_error "健康检查失败"
    fi
    echo ""
    print_info "日志文件: $FIREREDTTS3_LOG_FILE"
    print_info "查看日志: tail -f $FIREREDTTS3_LOG_FILE"
}

# ============ Seed-VC 独立服务（音声转换） ============

is_seedvc_running() {
    if [ -f "$SEEDVC_PID_FILE" ]; then
        local pid=$(cat "$SEEDVC_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$SEEDVC_PORT")" ] && return 0
            print_warn "Seed-VC 进程存活 (PID: $pid) 但端口 $SEEDVC_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Seed-VC 独立服务

# 停止 Seed-VC 独立服务

# 查看 Seed-VC 服务状态

# ============ MeanVC 独立服务管理 ============

# 检查 MeanVC 服务是否运行（进程存活 + 端口监听双条件）
is_meanvc_running() {
    if [ -f "$MEANVC_PID_FILE" ]; then
        local pid=$(cat "$MEANVC_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$MEANVC_PORT")" ] && return 0
            print_warn "MeanVC 进程存活 (PID: $pid) 但端口 $MEANVC_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 MeanVC 独立服务

# 停止 MeanVC 独立服务

# 查看 MeanVC 服务状态

# ============ Vevo 独立服务管理 ============

# 检查 Vevo 服务是否运行（进程存活 + 端口监听双条件）
is_vevo_running() {
    if [ -f "$VEVO_PID_FILE" ]; then
        local pid=$(cat "$VEVO_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$VEVO_PORT")" ] && return 0
            print_warn "Vevo 进程存活 (PID: $pid) 但端口 $VEVO_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Vevo 独立服务

# 停止 Vevo 独立服务

# 查看 Vevo 服务状态

# ============ so-vits-svc 独立服务管理 ============

# 检查 so-vits-svc 服务是否运行
is_sovits_running() {
    if [ -f "$SOVITS_PID_FILE" ]; then
        local pid=$(cat "$SOVITS_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$SOVITS_PORT")" ] && return 0
            print_warn "so-vits-svc 进程存活 (PID: $pid) 但端口 $SOVITS_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 so-vits-svc 独立服务

# 停止 so-vits-svc 独立服务

# 查看 so-vits-svc 服务状态

# ============ AuK 独立服务管理 ============

# 检查 AuK 服务是否运行
is_auk_running() {
    if [ -f "$AUK_PID_FILE" ]; then
        local pid=$(cat "$AUK_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$AUK_PORT")" ] && return 0
            print_warn "AuK 进程存活 (PID: $pid) 但端口 $AUK_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 AuK 独立服务

# 停止 AuK 独立服务

# 查看 AuK 服务状态

# ============ YuE2 独立服务（歌曲生成）============

is_yue_running() {
    if [ -f "$YUE_PID_FILE" ]; then
        local pid=$(cat "$YUE_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$YUE_PORT")" ] && return 0
            print_warn "YuE2 进程存活 (PID: $pid) 但端口 $YUE_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 YuE2 独立服务

# 停止 YuE2 独立服务

# 查看 YuE2 服务状态

# ============ Dasheng-AudioGen 独立服务（场景音频生成） ============

is_dasheng_running() {
    if [ -f "$DASHENG_PID_FILE" ]; then
        local pid=$(cat "$DASHENG_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$DASHENG_PORT")" ] && return 0
            print_warn "Dasheng 进程存活 (PID: $pid) 但端口 $DASHENG_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Dasheng-AudioGen 独立服务

# 停止 Dasheng-AudioGen 独立服务

# 查看 Dasheng-AudioGen 服务状态

# ============ Breeze TTS 2 独立服务（四模式 TTS）============

is_breeze_running() {
    if [ -f "$BREEZE_PID_FILE" ]; then
        local pid=$(cat "$BREEZE_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$BREEZE_PORT")" ] && return 0
            print_warn "Breeze 进程存活 (PID: $pid) 但端口 $BREEZE_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Breeze TTS 2 独立服务
do_start_breeze() {
    echo ""
    echo "========================================"
    echo "      Breeze TTS 2 独立服务启动"
    echo "========================================"
    echo ""

    resolve_gpu BREEZE_GPU "Breeze" 9000
    build_gpu_candidates BREEZE_GPU

    if is_breeze_running; then
        local current_pid=$(cat "$BREEZE_PID_FILE" 2>/dev/null)
        print_warn "Breeze 服务已在运行中"
        print_info "当前PID: $current_pid"
        print_info "服务端口: $BREEZE_PORT"
        print_info "健康检查: http://127.0.0.1:$BREEZE_PORT/health"
        exit 0
    fi

    if [ ! -f "$BREEZE_SCRIPT" ]; then
        print_error "Breeze 服务脚本不存在: $BREEZE_SCRIPT"
        exit 1
    fi

    # 检查模型文件（主权重分片 + 音频编解码器 + 推理代码，缺一拒绝启动）
    print_step "检查 Breeze TTS 2 模型文件..."
    local _bz_dir="$SCRIPT_DIR/models/Breeze-TTS/Breeze-TTS-2"
    local _bz_src="$SCRIPT_DIR/models/Breeze-TTS/breeze-tts"
    local _bz_missing=0
    [ -f "$_bz_dir/config.json" ] || { print_warn "缺失: 模型 config"; _bz_missing=1; }
    [ -f "$_bz_dir/model-00001-of-00002.safetensors" ] || { print_warn "缺失: 权重分片 1"; _bz_missing=1; }
    [ -f "$_bz_dir/model-00002-of-00002.safetensors" ] || { print_warn "缺失: 权重分片 2"; _bz_missing=1; }
    [ -f "$_bz_dir/audio_tokenizer/model.safetensors" ] || { print_warn "缺失: 音频编解码器"; _bz_missing=1; }
    [ -f "$_bz_src/breeze_infer/runtime.py" ] || { print_warn "缺失: 推理代码 breeze_infer"; _bz_missing=1; }
    [ -f "$SCRIPT_DIR/lib/breeze_deps/qwen_tts/__init__.py" ] || { print_warn "缺失: lib/breeze_deps (qwen-tts)"; _bz_missing=1; }
    if [ "$_bz_missing" = "1" ]; then
        print_error "Breeze 模型文件不完整（详见上方缺失清单），启动中止"
        print_info "模型目录: $_bz_dir"
        exit 1
    fi
    print_success "Breeze TTS 2 模型完整 (7.2GB)"

    # 主 .venv（transformers 4.57 + torch 2.8 兼容），服务 import backend 包，
    # 需要 JWT 密钥（与 dasheng/qwen3tts 一致）
    print_step "激活虚拟环境..."
    source "$VENV_PATH/bin/activate"
    print_success "虚拟环境已激活"
    _ensure_jwt_secret

    if [ "$OFFLINE_MODE" = true ] && [ -f "$ENV_FILE" ]; then
        print_step "加载离线模式环境变量..."
        source "$ENV_FILE"
        print_success "离线模式已启用"
    fi

    export BREEZE_HOST
    export BREEZE_PORT
    export HF_HUB_OFFLINE
    export IDLE_TIMEOUT
    export HEARTBEAT_INTERVAL
    export MAIN_HOST="127.0.0.1"
    export MAIN_PORT="$PORT"

    mkdir -p "$SCRIPT_DIR/logs/main" "$SCRIPT_DIR/logs/services"

    echo ""
    print_step "启动 Breeze TTS 2 独立服务..."
    print_info "服务端口: $BREEZE_PORT"
    print_info "GPU设备: $BREEZE_GPU（懒加载时由 gpu_picker 动态选卡）"
    print_info "日志文件: $BREEZE_STDOUT_FILE"
    print_info "加载策略: 懒加载（首次请求时加载，常驻 ~7.4GB 显存）"
    echo ""

    cd "$SCRIPT_DIR"
    rotate_stdout_log "$BREEZE_STDOUT_FILE"
    CUDA_VISIBLE_DEVICES="$BREEZE_GPU_CANDIDATES" GPU_CANDIDATES="$BREEZE_GPU_CANDIDATES" GPU_ID="$BREEZE_GPU" nohup python "$BREEZE_SCRIPT" >> "$BREEZE_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$BREEZE_PID_FILE"

    print_step "等待服务启动 (PID: $new_pid)..."
    echo ""

    # 懒加载：导入 + uvicorn 启动即就绪
    local bz_max_wait=$START_WAIT_NO_PRELOAD
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt $bz_max_wait ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$BREEZE_PORT/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "      Breeze TTS 2 服务启动成功"
                echo "========================================"
                print_success "服务状态: 运行中"
                print_info "进程PID:  $new_pid"
                print_info "服务端口: $BREEZE_PORT"
                print_info "健康检查: http://127.0.0.1:$BREEZE_PORT/health"
                print_info "日志文件: $BREEZE_STDOUT_FILE"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status-breeze"
                echo "  查看日志: tail -f $BREEZE_STDOUT_FILE"
                echo "  停止服务: $0 stop-breeze"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "Breeze 服务启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $BREEZE_STDOUT_FILE"
            rm -f "$BREEZE_PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$bz_max_wait"
    done

    echo ""
    print_warn "Breeze 服务启动超时 (${bz_max_wait}秒)"
    print_info "服务可能仍在初始化，请检查日志: tail -f $BREEZE_STDOUT_FILE"
}

# 停止 Breeze TTS 2 独立服务
do_stop_breeze() {
    echo "----------------------------------------"
    echo "      Breeze TTS 2 独立服务停止"
    echo "----------------------------------------"

    local pid=""

    if is_breeze_running; then
        pid=$(cat "$BREEZE_PID_FILE" 2>/dev/null)
        print_info "发现运行中的 Breeze 服务 (PID: $pid)"
    else
        pid=$(pgrep -f "$BREEZE_SCRIPT" 2>/dev/null | head -1)
        if [ -n "$pid" ]; then
            print_warn "PID 文件不存在，但找到运行中的 Breeze 进程 (PID: $pid)"
        else
            print_info "Breeze 服务未运行"
            if [ -f "$BREEZE_PID_FILE" ]; then
                rm -f "$BREEZE_PID_FILE"
            fi
            return 0
        fi
    fi

    print_step "正在停止服务..."
    stop_pid_group "$pid"

    local count=0
    while [ $count -lt 10 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "Breeze 服务已停止"
            rm -f "$BREEZE_PID_FILE"
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done

    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    stop_pid_group_kill "$pid"
    sleep 1

    if ! kill -0 "$pid" 2>/dev/null; then
        print_success "Breeze 服务已强制停止"
        rm -f "$BREEZE_PID_FILE"
    else
        print_error "无法停止 Breeze 服务 (PID: $pid)"
    fi
}

# 查看 Breeze TTS 2 服务状态
do_status_breeze() {
    echo ""
    echo "========================================"
    echo "      Breeze TTS 2 独立服务状态"
    echo "========================================"
    echo ""

    if ! is_breeze_running; then
        print_warn "Breeze 服务未运行"
        if [ -f "$BREEZE_PID_FILE" ]; then
            rm -f "$BREEZE_PID_FILE"
        fi
        echo ""
        print_info "该服务已下架（catalog: retired），入口见 usage()；回滚请改 catalog kind"
        exit 0
    fi

    local pid=$(cat "$BREEZE_PID_FILE" 2>/dev/null)
    print_success "Breeze 服务运行中"
    print_info "进程PID:  $pid"
    print_info "服务端口: $BREEZE_PORT"

    local health=$(curl -s --max-time 3 "http://127.0.0.1:$BREEZE_PORT/health" 2>/dev/null)
    if [ -n "$health" ]; then
        print_info "健康检查: 通过"
        echo ""
        echo "$health" | python -m json.tool 2>/dev/null || echo "$health"
    else
        print_error "健康检查失败"
    fi
    echo ""
    print_info "日志文件: $BREEZE_LOG_FILE"
    print_info "查看日志: tail -f $BREEZE_LOG_FILE"
}

# ============ Ming-3.0-tts 独立服务（蚂蚁 inclusionAI，0.5B 七模式 TTS）============

is_mingtts_running() {
    if [ -f "$MINGTTS_PID_FILE" ]; then
        local pid=$(cat "$MINGTTS_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$MINGTTS_PORT")" ] && return 0
            print_warn "Ming-3.0-tts supervisor 进程存活 (PID: $pid) 但端口 $MINGTTS_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Ming-3.0-tts 独立服务（supervisor 常驻懒加载，worker 用独立 venv）
do_start_mingtts() {
    echo ""
    echo "========================================"
    echo "      Ming-3.0-tts 独立服务启动"
    echo "========================================"
    echo ""

    resolve_gpu MINGTTS_GPU "Ming-3.0-tts" 7000
    build_gpu_candidates MINGTTS_GPU

    if is_mingtts_running; then
        local current_pid=$(cat "$MINGTTS_PID_FILE" 2>/dev/null)
        print_warn "Ming-3.0-tts 服务已在运行中"
        print_info "当前PID: $current_pid"
        print_info "服务端口: $MINGTTS_PORT"
        print_info "健康检查: http://127.0.0.1:$MINGTTS_PORT/health"
        exit 0
    fi

    if [ ! -f "$MINGTTS_SCRIPT" ]; then
        print_error "Ming-3.0-tts 服务脚本不存在: $MINGTTS_SCRIPT"
        exit 1
    fi

    # 独立 venv（Python 3.11 + torch 2.6.0 + pynini），不经主 .venv
    if [ ! -x "$MINGTTS_VENV/bin/python" ]; then
        print_error "Ming-3.0-tts 独立虚拟环境不存在: $MINGTTS_VENV/bin/python"
        print_info "部署方式见 envs/Ming-3.0-tts（GitHub inclusionAI/Ming-3.0-tts + pip 依赖）"
        exit 1
    fi

    # 检查模型文件（主权重 + 说话人编码器 + 推理代码，缺一拒绝启动）
    print_step "检查 Ming-3.0-tts 模型文件..."
    local _ming_missing=0
    [ -f "$SCRIPT_DIR/models/Ming-3.0-tts-0.5B/config.json" ] || { print_warn "缺失: 模型 config"; _ming_missing=1; }
    [ -f "$SCRIPT_DIR/models/Ming-3.0-tts-0.5B/model.safetensors" ] || { print_warn "缺失: 模型权重"; _ming_missing=1; }
    [ -f "$SCRIPT_DIR/models/Ming-3.0-tts-0.5B/campplus.onnx" ] || { print_warn "缺失: 说话人编码器 campplus.onnx"; _ming_missing=1; }
    [ -f "$SCRIPT_DIR/envs/Ming-3.0-tts/ming_tts.py" ] || { print_warn "缺失: 推理代码 ming_tts.py"; _ming_missing=1; }
    if [ "$_ming_missing" = "1" ]; then
        print_error "Ming-3.0-tts 模型文件不完整（详见上方缺失清单），启动中止"
        print_info "模型目录: $SCRIPT_DIR/models/Ming-3.0-tts-0.5B"
        exit 1
    fi
    print_success "Ming-3.0-tts 模型完整 (~3GB)"

    # 不 source 主 .venv：Ming 用自己的 venv，且不 import backend 包，无 JWT 密钥依赖

    if [ "$OFFLINE_MODE" = true ] && [ -f "$ENV_FILE" ]; then
        print_step "加载离线模式环境变量..."
        source "$ENV_FILE"
        print_success "离线模式已启用"
    fi

    export MINGTTS_HOST
    export MINGTTS_PORT
    export MINGTTS_VENV
    export HF_HUB_OFFLINE
    export IDLE_TIMEOUT
    export HEARTBEAT_INTERVAL
    export MAIN_HOST="127.0.0.1"
    export MAIN_PORT="$PORT"

    mkdir -p "$SCRIPT_DIR/logs/main" "$SCRIPT_DIR/logs/services"

    echo ""
    print_step "启动 Ming-3.0-tts 独立服务..."
    print_info "服务端口: $MINGTTS_PORT"
    print_info "GPU设备: $MINGTTS_GPU（懒加载时由 gpu_picker 动态选卡）"
    print_info "日志文件: $MINGTTS_STDOUT_FILE"
    print_info "加载策略: 懒加载（首次请求时加载，峰值 ~5.5GB 显存）"
    echo ""

    cd "$SCRIPT_DIR"
    rotate_stdout_log "$MINGTTS_STDOUT_FILE"
    CUDA_VISIBLE_DEVICES="$MINGTTS_GPU_CANDIDATES" GPU_CANDIDATES="$MINGTTS_GPU_CANDIDATES" GPU_ID="$MINGTTS_GPU" nohup "$MINGTTS_VENV/bin/python" "$MINGTTS_SCRIPT" >> "$MINGTTS_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$MINGTTS_PID_FILE"

    print_step "等待服务启动 (PID: $new_pid)..."
    echo ""

    # 懒加载：导入 + uvicorn 启动即就绪
    local ming_max_wait=$START_WAIT_NO_PRELOAD
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt $ming_max_wait ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$MINGTTS_PORT/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "      Ming-3.0-tts 服务启动成功"
                echo "========================================"
                print_success "服务状态: 运行中"
                print_info "进程PID:  $new_pid"
                print_info "服务端口: $MINGTTS_PORT"
                print_info "健康检查: http://127.0.0.1:$MINGTTS_PORT/health"
                print_info "日志文件: $MINGTTS_STDOUT_FILE"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status-mingtts"
                echo "  查看日志: tail -f $MINGTTS_STDOUT_FILE"
                echo "  停止服务: $0 stop-mingtts"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "Ming-3.0-tts 服务启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $MINGTTS_STDOUT_FILE"
            rm -f "$MINGTTS_PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$ming_max_wait"
    done

    echo ""
    print_warn "Ming-3.0-tts 服务启动超时 (${ming_max_wait}秒)"
    print_info "服务可能仍在初始化，请检查日志: tail -f $MINGTTS_STDOUT_FILE"
}

# 停止 Ming-3.0-tts 独立服务（杀 supervisor 进程组：worker 以 start_new_session 挂在组内）
do_stop_mingtts() {
    echo "----------------------------------------"
    echo "      Ming-3.0-tts 独立服务停止"
    echo "----------------------------------------"

    local pid=""

    if is_mingtts_running; then
        pid=$(cat "$MINGTTS_PID_FILE" 2>/dev/null)
        print_info "发现运行中的 Ming-3.0-tts 服务 (PID: $pid)"
    else
        pid=$(pgrep -f "$MINGTTS_SCRIPT" 2>/dev/null | head -1)
        if [ -n "$pid" ]; then
            print_warn "PID 文件不存在，但找到运行中的 Ming-3.0-tts 进程 (PID: $pid)"
        else
            print_info "Ming-3.0-tts 服务未运行"
            rm -f "$MINGTTS_PID_FILE"
            return 0
        fi
    fi

    print_step "正在停止服务（连同 worker 子进程）..."
    stop_pid_group "$pid"

    local count=0
    while [ $count -lt 10 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "Ming-3.0-tts 服务已停止"
            rm -f "$MINGTTS_PID_FILE"
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done

    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    stop_pid_group_kill "$pid"
    sleep 1

    if ! kill -0 "$pid" 2>/dev/null; then
        print_success "Ming-3.0-tts 服务已强制停止"
        rm -f "$MINGTTS_PID_FILE"
    else
        print_error "无法停止 Ming-3.0-tts 服务 (PID: $pid)"
    fi
}

# 查看 Ming-3.0-tts 服务状态
do_status_mingtts() {
    echo ""
    echo "========================================"
    echo "      Ming-3.0-tts 独立服务状态"
    echo "========================================"
    echo ""

    if ! is_mingtts_running; then
        print_warn "Ming-3.0-tts 服务未运行"
        if [ -f "$MINGTTS_PID_FILE" ]; then
            rm -f "$MINGTTS_PID_FILE"
        fi
        echo ""
        print_info "该服务已下架（catalog: retired），入口见 usage()；回滚请改 catalog kind"
        exit 0
    fi

    local pid=$(cat "$MINGTTS_PID_FILE" 2>/dev/null)
    print_success "Ming-3.0-tts 服务运行中"
    print_info "进程PID:  $pid"
    print_info "服务端口: $MINGTTS_PORT"

    local health=$(curl -s --max-time 3 "http://127.0.0.1:$MINGTTS_PORT/health" 2>/dev/null)
    if [ -n "$health" ]; then
        print_info "健康检查: 通过"
        echo ""
        echo "$health" | python -m json.tool 2>/dev/null || echo "$health"
    else
        print_error "健康检查失败"
    fi
    echo ""
    print_info "日志文件: $MINGTTS_LOG_FILE"
    print_info "查看日志: tail -f $MINGTTS_LOG_FILE"
}

# ============ audio.cpp 统一推理服务（GGUF 单二进制，29 模型显存轮换）============

AUDIOCPP_DIR="/mnt/test/scripts/VersTTS/audiocpp-test"
AUDIOCPP_PID_FILE="$SCRIPT_DIR/run/audiocpp.pid"
AUDIOCPP_STDOUT_FILE="$SCRIPT_DIR/logs/services/audiocpp.log"
AUDIOCPP_PORT="${AUDIOCPP_PORT:-8390}"
AUDIOCPP_GPU="${AUDIOCPP_GPU:-3}"
NVLIB_DIR="$SCRIPT_DIR/.venv/lib/python3.11/site-packages/nvidia"

is_audiocpp_running() {
    if [ -f "$AUDIOCPP_PID_FILE" ]; then
        local pid=$(cat "$AUDIOCPP_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
    fi
    # 兜底：按端口探测（进程可能不是本脚本拉起的）
    [ -n "$(get_pid_by_port "$AUDIOCPP_PORT")" ] && return 0
    return 1
}

do_start_audiocpp() {
    echo ""
    echo "========================================"
    echo "      audio.cpp 统一推理服务启动"
    echo "========================================"
    echo ""

    if is_audiocpp_running; then
        print_warn "audio.cpp 服务已在运行中"
        print_info "服务端口: $AUDIOCPP_PORT"
        print_info "健康检查: http://127.0.0.1:$AUDIOCPP_PORT/health"
        exit 0
    fi

    if [ ! -x "$AUDIOCPP_DIR/audiocpp_server" ]; then
        print_error "audiocpp_server 二进制不存在: $AUDIOCPP_DIR/audiocpp_server"
        exit 1
    fi
    if [ ! -f "$AUDIOCPP_DIR/server_full.json" ]; then
        print_error "服务配置不存在: $AUDIOCPP_DIR/server_full.json"
        exit 1
    fi

    mkdir -p "$SCRIPT_DIR/logs/services"

    echo ""
    print_step "启动 audio.cpp 服务..."
    print_info "服务端口: $AUDIOCPP_PORT"
    print_info "GPU设备: $AUDIOCPP_GPU"
    print_info "已注册模型: $(python3 -c "import json;print(len(json.load(open('$AUDIOCPP_DIR/server_full.json'))['models']))" 2>/dev/null || echo '?') 个（lazy_load，显存自动轮换）"
    print_info "日志文件: $AUDIOCPP_STDOUT_FILE"
    echo ""

    rotate_stdout_log "$AUDIOCPP_STDOUT_FILE"
    # cwd 必须在部署目录：非 DEPLOYMENT_BUILD 二进制按 cwd 上溯查找 model_specs/
    (cd "$AUDIOCPP_DIR" && \
        LD_LIBRARY_PATH="$NVLIB_DIR/cublas/lib:$NVLIB_DIR/cuda_runtime/lib:$NVLIB_DIR/cufft/lib:$NVLIB_DIR/curand/lib:$NVLIB_DIR/nccl/lib" \
        nohup "$AUDIOCPP_DIR/audiocpp_server" --config "$AUDIOCPP_DIR/server_full.json" --ui-management \
        >> "$AUDIOCPP_STDOUT_FILE" 2>&1 & echo $! > "$AUDIOCPP_PID_FILE")
    local pid=$(cat "$AUDIOCPP_PID_FILE")
    sleep 5

    if kill -0 "$pid" 2>/dev/null; then
        print_success "audio.cpp 服务启动成功 (PID: $pid)"
        print_info "健康检查: curl http://127.0.0.1:$AUDIOCPP_PORT/health"
    else
        print_error "audio.cpp 服务启动失败，查看日志: tail -50 $AUDIOCPP_STDOUT_FILE"
        rm -f "$AUDIOCPP_PID_FILE"
        exit 1
    fi
}

do_stop_audiocpp() {
    echo ""
    if ! is_audiocpp_running; then
        print_warn "audio.cpp 服务未运行"
        rm -f "$AUDIOCPP_PID_FILE"
        return
    fi
    local pid=$(get_pid_by_port "$AUDIOCPP_PORT")
    [ -z "$pid" ] && pid=$(cat "$AUDIOCPP_PID_FILE" 2>/dev/null)
    print_step "停止 audio.cpp 服务 (PID: $pid)..."
    kill "$pid" 2>/dev/null
    # GGML 子进程可能需要强杀释放显存
    sleep 5
    kill -0 "$pid" 2>/dev/null && { kill -9 "$pid" 2>/dev/null; sleep 2; }
    rm -f "$AUDIOCPP_PID_FILE"
    print_success "audio.cpp 服务已停止"
}

do_status_audiocpp() {
    echo ""
    if ! is_audiocpp_running; then
        print_warn "audio.cpp 服务未运行"
        print_info "启动服务: $0 start-audiocpp"
        exit 0
    fi
    print_success "audio.cpp 服务运行中"
    print_info "服务端口: $AUDIOCPP_PORT"
    local health=$(curl -s --max-time 3 "http://127.0.0.1:$AUDIOCPP_PORT/health" 2>/dev/null)
    if [ -n "$health" ]; then
        print_info "健康检查: 通过"
        echo "$health" | python3 -m json.tool 2>/dev/null || echo "$health"
    else
        print_error "健康检查失败"
    fi
}

# ============ Faster CosyVoice 独立服务（vLLM 加速 CosyVoice3 零样本克隆）============

is_fcv_running() {
    # 检查 supervisor（8319 常驻）是否存活；fcv 本体（8318）由 supervisor 懒加载
    if [ -f "$FCV_SIDECAR_PID_FILE" ]; then
        local pid=$(cat "$FCV_SIDECAR_PID_FILE" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            [ -n "$(get_pid_by_port "$FCV_SIDECAR_PORT")" ] && return 0
            print_warn "fcv supervisor 进程存活 (PID: $pid) 但端口 $FCV_SIDECAR_PORT 未监听，判定为僵尸进程"
        fi
    fi
    return 1
}

# 启动 Faster CosyVoice 懒加载监管服务（supervisor 常驻，fcv 本体按需拉起）
do_start_fcosyvoice() {
    echo ""
    echo "========================================"
    echo "    Faster CosyVoice 懒加载服务启动"
    echo "========================================"
    echo ""

    resolve_gpu FCV_GPU "Faster CosyVoice" 18000
    build_gpu_candidates FCV_GPU

    if is_fcv_running; then
        local current_pid=$(cat "$FCV_SIDECAR_PID_FILE" 2>/dev/null)
        print_warn "Faster CosyVoice supervisor 已在运行中"
        print_info "当前PID: $current_pid"
        print_info "监管端口: $FCV_SIDECAR_PORT（fcv 本体: $FCV_PORT）"
        print_info "健康检查: http://127.0.0.1:$FCV_SIDECAR_PORT/health"
        exit 0
    fi

    if [ ! -d "$FCV_DIR" ]; then
        print_error "Faster CosyVoice 仓库不存在: $FCV_DIR"
        print_info "请先克隆并部署: cd $(dirname "$FCV_DIR") && git clone https://github.com/yuekai/faster-cosyvoice.git"
        exit 1
    fi

    # 检查模型文件（vLLM 主模型 + DSpark 草稿模型 + token2wav 三件套，缺一拒绝启动）
    print_step "检查 Faster CosyVoice 模型文件..."
    local _fcv_missing=0
    [ -f "$FCV_DIR/models/Fun-CosyVoice3-0.5B-2512-LLM-HF/config.json" ] || { print_warn "缺失: LLM 主模型 config"; _fcv_missing=1; }
    [ -f "$FCV_DIR/models/Fun-CosyVoice3-0.5B-2512-LLM-HF/model.safetensors" ] || { print_warn "缺失: LLM 主模型权重"; _fcv_missing=1; }
    [ -f "$FCV_DIR/models/cosyvoice3_llm_dspark/config.json" ] || { print_warn "缺失: DSpark 草稿模型 config"; _fcv_missing=1; }
    [ -f "$FCV_DIR/models/cosyvoice3_llm_dspark/model.safetensors" ] || { print_warn "缺失: DSpark 草稿模型权重"; _fcv_missing=1; }
    [ -f "$FCV_DIR/models/Fun-CosyVoice3-0.5B-2512/campplus.onnx" ] || { print_warn "缺失: token2wav campplus"; _fcv_missing=1; }
    [ -f "$FCV_DIR/models/Fun-CosyVoice3-0.5B-2512/hift.pt" ] || { print_warn "缺失: token2wav hift"; _fcv_missing=1; }
    [ -f "$FCV_DIR/.venv/bin/python" ] || { print_warn "缺失: 独立 venv (.venv)"; _fcv_missing=1; }
    if [ "$_fcv_missing" = "1" ]; then
        print_error "Faster CosyVoice 部署不完整（详见上方缺失清单），启动中止"
        print_info "仓库目录: $FCV_DIR"
        exit 1
    fi
    print_success "Faster CosyVoice 模型完整 (~3.2GB)"

    # supervisor 用主 .venv（需 backend 包做心跳注册与 gpu_picker 选卡）
    print_step "激活虚拟环境..."
    source "$VENV_PATH/bin/activate"
    print_success "虚拟环境已激活"
    _ensure_jwt_secret

    mkdir -p "$SCRIPT_DIR/logs/services"

    echo ""
    print_step "启动 fcv supervisor..."
    print_info "监管端口: $FCV_SIDECAR_PORT（fcv 本体按需拉起: $FCV_PORT）"
    print_info "加载策略: 懒加载（首请求冷启动 ~150s，空闲 ${IDLE_TIMEOUT}s 自动卸载释放整卡）"
    print_info "日志文件: $FCV_STDOUT_FILE"
    echo ""

    cd "$SCRIPT_DIR"
    rotate_stdout_log "$FCV_STDOUT_FILE"
    FCV_SIDECAR_PORT="$FCV_SIDECAR_PORT" \
    FCOSYVOICE_PORT="$FCV_PORT" \
    FCV_DIR="$FCV_DIR" \
    FCV_STDOUT="$FCV_STDOUT_FILE" \
    GPU_CANDIDATES="$FCV_GPU_CANDIDATES" \
    GPU_ID="$FCV_GPU" \
    IDLE_TIMEOUT="$IDLE_TIMEOUT" \
    HEARTBEAT_INTERVAL="$HEARTBEAT_INTERVAL" \
    MAIN_HOST="127.0.0.1" \
    MAIN_PORT="$PORT" \
    nohup python "$FCV_SIDECAR_SCRIPT" >> "$FCV_STDOUT_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$FCV_SIDECAR_PID_FILE"

    # supervisor 不加载模型，秒级就绪
    print_step "等待 supervisor 启动 (PID: $new_pid)..."
    local count=0
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    while [ $count -lt $START_WAIT_NO_PRELOAD ]; do
        if kill -0 "$new_pid" 2>/dev/null; then
            if curl -s "http://127.0.0.1:$FCV_SIDECAR_PORT/health" >/dev/null 2>&1; then
                echo ""
                echo ""
                echo "========================================"
                echo "    Faster CosyVoice 懒加载服务启动成功"
                echo "========================================"
                print_success "supervisor 状态: 运行中"
                print_info "进程PID:  $new_pid"
                print_info "监管端口: $FCV_SIDECAR_PORT"
                print_info "fcv 本体: 未加载（首请求自动冷启动，约 150s）"
                print_info "日志文件: $FCV_STDOUT_FILE"
                echo ""
                print_info "常用命令:"
                echo "  查看状态: $0 status-fcosyvoice"
                echo "  查看日志: tail -f $FCV_STDOUT_FILE"
                echo "  停止服务: $0 stop-fcosyvoice"
                echo "========================================"
                exit 0
            fi
        else
            echo ""
            echo ""
            print_error "fcv supervisor 启动失败 - 进程已退出"
            print_info "查看错误日志:"
            echo "  tail -n 50 $FCV_STDOUT_FILE"
            rm -f "$FCV_SIDECAR_PID_FILE"
            exit 1
        fi
        sleep 1
        count=$((count + 1))
        printf "\r  %s  等待中... %d/%d 秒" "${spin:$((count % 10)):1}" "$count" "$START_WAIT_NO_PRELOAD"
    done

    echo ""
    print_warn "fcv supervisor 启动超时 (${START_WAIT_NO_PRELOAD}秒)"
    print_info "请检查日志: tail -f $FCV_STDOUT_FILE"
}

# 停止 Faster CosyVoice 懒加载服务（supervisor 停止时自动杀掉 fcv 本体）
do_stop_fcosyvoice() {
    echo "----------------------------------------"
    echo "    Faster CosyVoice 懒加载服务停止"
    echo "----------------------------------------"

    local pid=""

    if is_fcv_running; then
        pid=$(cat "$FCV_SIDECAR_PID_FILE" 2>/dev/null)
        print_info "发现运行中的 fcv supervisor (PID: $pid)"
    else
        pid=$(get_pid_by_port "$FCV_SIDECAR_PORT")
        if [ -z "$pid" ]; then
            pid=$(pgrep -f "fcosyvoice_service.py" 2>/dev/null | head -1)
        fi
        if [ -n "$pid" ]; then
            print_warn "PID 文件不存在，但找到运行中的 fcv supervisor 进程 (PID: $pid)"
        else
            print_info "Faster CosyVoice 服务未运行"
            rm -f "$FCV_SIDECAR_PID_FILE"
            # 兜底清理可能残留的 fcv 本体进程（supervisor 已死时）
            pkill -f "faster_cosyvoice.server.cli" 2>/dev/null && print_info "已清理残留的 fcv 本体进程" || true
            return 0
        fi
    fi

    print_step "正在停止服务（含 fcv 本体进程树）..."
    kill "$pid" 2>/dev/null || true

    local count=0
    while [ $count -lt 15 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo ""
            print_success "Faster CosyVoice 服务已停止"
            rm -f "$FCV_SIDECAR_PID_FILE" "$FCV_PID_FILE"
            # fcv 本体兜底清理（supervisor 正常路径已在 lifespan 里杀干净）
            pkill -f "faster_cosyvoice.server.cli" 2>/dev/null || true
            return 0
        fi
        sleep 1
        count=$((count + 1))
        echo -n "."
    done

    echo ""
    print_warn "优雅终止超时，执行强制停止..."
    kill -9 "$pid" 2>/dev/null || true
    pkill -9 -f "faster_cosyvoice.server.cli" 2>/dev/null || true
    pkill -9 -f "fcosyvoice_service.py" 2>/dev/null || true
    sleep 2

    rm -f "$FCV_SIDECAR_PID_FILE" "$FCV_PID_FILE"
    if ! kill -0 "$pid" 2>/dev/null; then
        print_success "Faster CosyVoice 服务已强制停止"
    else
        print_error "无法停止 fcv supervisor (PID: $pid)"
    fi
}

# 查看 Faster CosyVoice 服务状态
do_status_fcosyvoice() {
    echo ""
    echo "========================================"
    echo "    Faster CosyVoice 懒加载服务状态"
    echo "========================================"
    echo ""

    if ! is_fcv_running; then
        print_warn "Faster CosyVoice 服务未运行"
        rm -f "$FCV_SIDECAR_PID_FILE"
        echo ""
        print_info "启动服务:"
        echo "  $0 start-fcosyvoice"
        exit 0
    fi

    local pid=$(cat "$FCV_SIDECAR_PID_FILE" 2>/dev/null)
    print_success "fcv supervisor 运行中"
    print_info "进程PID:  $pid"
    print_info "监管端口: $FCV_SIDECAR_PORT"

    # /status 反映 fcv 本体加载状态（/health 仅 supervisor 存活）
    local st=$(curl -s --max-time 3 "http://127.0.0.1:$FCV_SIDECAR_PORT/status" 2>/dev/null)
    if [ -n "$st" ]; then
        print_info "当前状态:"
        echo "$st" | python -m json.tool 2>/dev/null || echo "$st"
    else
        print_error "supervisor 状态查询失败"
    fi
    echo ""
    print_info "日志文件: $FCV_STDOUT_FILE"
    print_info "查看日志: tail -f $FCV_STDOUT_FILE"
}

# ============ 主逻辑 ============

# 解析命令
COMMAND=""
if [ $# -eq 0 ]; then
    usage
fi

COMMAND="$1"
shift

# 解析选项
while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help)
            usage
            ;;
        --host)
            HOST="$2"
            shift 2
            ;;
        --port)
            PORT="$2"
            shift 2
            ;;
        --skip-check)
            SKIP_CHECK=true
            shift
            ;;
        --reload)
            RELOAD=true
            shift
            ;;
        --offline)
            OFFLINE_MODE=true
            shift
            ;;
        *)
            print_error "未知选项: $1"
            usage
            ;;
    esac
done

# 执行命令
case "$COMMAND" in
    start)
        do_start
        ;;
    stop)
        do_stop
        ;;
    restart)
        do_restart
        ;;
    status)
        do_status
        ;;
    stop-main)
        do_stop_main
        ;;
    restart-main)
        do_stop_main
        sleep 2
        do_start
        ;;
    # ---- 子服务四连命令：一张服务表 + 分发循环（原为 88 段重复样板）----
    # 表内每个服务必须有 do_start_<svc> / do_stop_<svc> / do_status_<svc>。
    # 注意 dasheng 的 restart 历史上缺 sleep 2（唯一漂移），此处统一补齐。
    start-*|stop-*|restart-*|status-*)
        # P5：SUBSERVICE_LIST 由目录生成（kind != retired 的全部条目）
        # 评审 2567602 #6377 高危：原实现 2>/dev/null 吞错 + set -e 下
        # python/catalog 任一环节失败会静默退出脚本；输出为空时全部命令误报
        # "未知命令"。加失败与空值校验。
        if ! SUBSERVICE_LIST=$("$SCRIPT_DIR/.venv/bin/python" -c "
import yaml
data = yaml.safe_load(open('$SCRIPT_DIR/services/catalog.yaml'))
ids = [s['id'] for s in data['services'] if s.get('kind') != 'retired']
print(' '.join(ids))
"); then
            print_error "解析 services/catalog.yaml 失败，请检查 .venv 与 PyYAML 是否可用"
            exit 1
        fi
        if [ -z "$SUBSERVICE_LIST" ]; then
            print_error "services/catalog.yaml 中没有任何可用服务（全部为 retired？）"
            exit 1
        fi
        _svc="${COMMAND#*-}"
        _action="${COMMAND%%-*}"
        case " $SUBSERVICE_LIST " in
            *" $_svc "*)
                ;;
            *)
                print_error "未知命令: $COMMAND"
                usage
                exit 1
                ;;
        esac
        # P5 分派：标准形态（supervisor/cpu）走通用函数；
        # sidecar/standalone 暂走原专用函数（后续逐个迁移）
        _kind=$(svc_meta "$_svc" kind)
        case "$_kind" in
            supervisor|cpu)
                case "$_action" in
                    start)  start_service "$_svc" ;;
                    stop)   stop_service "$_svc" ;;
                    restart)
                        stop_service "$_svc"
                        sleep 2
                        start_service "$_svc"
                        ;;
                    status) status_service "$_svc" ;;
                esac
                ;;
            *)
                case "$_action" in
                    start)
                        "do_start_${_svc//-/_}"
                        ;;
                    stop)
                        "do_stop_${_svc//-/_}"
                        ;;
                    restart)
                        "do_stop_${_svc//-/_}"
                        sleep 2
                        "do_start_${_svc//-/_}"
                        ;;
                    status)
                        "do_status_${_svc//-/_}"
                        ;;
                esac
                ;;
        esac
        ;;
    *)
        print_error "未知命令: $COMMAND"
        usage
        ;;
esac
