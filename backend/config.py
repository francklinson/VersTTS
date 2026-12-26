#!/usr/bin/env python3
"""
VersTTS 全局配置
所有配置项可通过环境变量覆盖（由 start_server.sh 导出）
"""

import os
import sys

# P2（统一集群管理）：服务地址唯一事实源 services/catalog.yaml。
# 常量名与 import 兼容性保持不变，仅值源换为目录生成。
# 优先级语义不变：非空环境变量 > 目录值（见 backend/core/cluster.py）。
# 注意：这里不能用 `from backend.core.cluster import ...`——backend/__init__ 会拉起
# main → lifespan → config，形成循环导入。用 importlib 直接按文件路径加载，绕开包链。
import importlib.util as _ilu
_cluster_spec = _ilu.spec_from_file_location(
    "_verstts_cluster", os.path.join(os.path.dirname(os.path.abspath(__file__)), "core", "cluster.py"))
_cluster_mod = _ilu.module_from_spec(_cluster_spec)
_cluster_spec.loader.exec_module(_cluster_mod)
_catalog = _cluster_mod.catalog

# ========== 服务配置 ==========
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))

# OmniVoice 独立服务配置
# 端口默认值需与 start_server.sh 中的子服务端口保持一致
OMNIVOICE_HOST = _catalog.host("omnivoice")
OMNIVOICE_PORT = _catalog.port("omnivoice")

# audio.cpp 统一推理服务（ggml 单二进制，29 个模型全注册，lazy_load + 显存轮换）
AUDIOCPP_HOST = _catalog.host("audiocpp")
AUDIOCPP_PORT = _catalog.port("audiocpp")

# CosyVoice 独立服务配置
COSYVOICE_HOST = _catalog.host("cosyvoice")
COSYVOICE_PORT = _catalog.port("cosyvoice")

# PilotTTS 独立服务配置
PILOTTS_HOST = _catalog.host("pilottts")
PILOTTS_PORT = _catalog.port("pilottts")

# GPT-SoVITS 独立服务配置
GPTSOVITS_HOST = _catalog.host("gptsovits")
GPTSOVITS_PORT = _catalog.port("gptsovits")

# Fish-Speech 独立服务配置
FISHSPEECH_HOST = _catalog.host("fishspeech")
# 注意：原默认 8005 与 audio-anomaly-detection-api 服务冲突，改为 8011
# （与现有独立服务端口序列 8007/8008/8009/8010 相邻且空闲）
FISHSPEECH_PORT = _catalog.port("fishspeech")

# FireRedTTS3 独立服务配置（需要 transformers 5.x，与 OmniVoice 同构）
# 24 语种 + 21 中文方言零样本克隆，及音色设计/语义编辑/声学编辑
FIREREDTTS3_HOST = _catalog.host("fireredtts3")
FIREREDTTS3_PORT = _catalog.port("fireredtts3")

# Seed-VC 独立服务配置（音声转换：音频→音频，非 TTS）
# 源音频内容 + 目标参考音色 → 转换音频
SEEDVC_HOST = _catalog.host("seedvc")
SEEDVC_PORT = _catalog.port("seedvc")

# MeanVC 独立服务配置（音声转换：音频→音频，非 TTS；16kHz 流式 MeanFlow）
MEANVC_HOST = _catalog.host("meanvc")
MEANVC_PORT = _catalog.port("meanvc")

# Vevo 独立服务配置（音声转换：音频→音频，非 TTS；Amphion Vevo-Timbre，24kHz）
VEVO_HOST = _catalog.host("vevo")
VEVO_PORT = _catalog.port("vevo")

# so-vits-svc 独立服务配置（歌声转换 SVC + 模型训练；音色来自训练好的模型，44.1kHz）
SOVITS_HOST = _catalog.host("sovits")
SOVITS_PORT = _catalog.port("sovits")

# AuK 独立服务配置（腾讯混元开源语音生成+编辑基础模型，24kHz）
# 零样本克隆/音色描述合成 TTS + 内容/声学/副语言编辑 + 增强/分离，18 种任务模式
AUK_HOST = _catalog.host("auk")
AUK_PORT = _catalog.port("auk")

# YuE2 独立服务配置（m-a-p 歌词→完整歌曲生成，48kHz 立体声）
# 输入歌词+风格，输出带人声和伴奏的整首歌曲；运行在独立 venv（envs/YuE/.venv，Python 3.12）
YUE_HOST = _catalog.host("yue")
YUE_PORT = _catalog.port("yue")

# VoxCPM 独立服务配置（从主进程本地引擎拆出，2026-09）
VOXCPM_HOST = _catalog.host("voxcpm")
VOXCPM_PORT = _catalog.port("voxcpm")

# dots.tts 独立服务配置（从主进程本地引擎拆出，2026-09）
DOTSTTS_HOST = _catalog.host("dotstts")
DOTSTTS_PORT = _catalog.port("dotstts")

# Qwen3-TTS 独立服务配置（从主进程本地引擎拆出，2026-09）
QWEN3TTS_HOST = _catalog.host("qwen3tts")
QWEN3TTS_PORT = _catalog.port("qwen3tts")

# IndexTTS 独立服务配置（从主进程本地引擎拆出，2026-09）
INDEXTTS_HOST = _catalog.host("indextts")
INDEXTTS_PORT = _catalog.port("indextts")

# Dasheng-AudioGen 音频生成微服务（小米；文本→语音/音乐/音效/环境声统一生成）
DASHENG_HOST = _catalog.host("dasheng")
DASHENG_PORT = _catalog.port("dasheng")

# Breeze TTS 2 独立服务（BreezeBlue；四模式 TTS：纯文本/音色设计/克隆/克隆+指令）
BREEZE_HOST = _catalog.host("breeze")
BREEZE_PORT = _catalog.port("breeze")

# Faster CosyVoice 独立服务（yuekai/faster-cosyvoice；vLLM+投机解码高性能 CosyVoice3，
# 零样本克隆，部署在 envs/faster-cosyvoice 独立 uv venv）。
# 8318 = fcv 本体（懒加载，由 supervisor 拉起/卸载）；8319 = supervisor
# （常驻，/generate 转发 + 空闲卸载 + 注册表心跳）。主链路一律走 supervisor。
FCOSYVOICE_HOST = _catalog.host("fcosyvoice")
FCOSYVOICE_PORT = _catalog.port("fcosyvoice")
# 评审 2567602 高危：field() 不读环境变量且缺失静默 None——改用 env_field
# （非空环境变量 > 目录值 > 显式报错），保留原环境变量名兼容
FCOSYVOICE_SUPERVISOR_PORT = _catalog.env_field(
    "fcosyvoice", "supervisor_port", "FCOSYVOICE_SUPERVISOR_PORT")

# Drama 3 懒加载监管服务（Fish Audio Drama 3 int4，35B MoE TTS，经 SGLang-Omni 服务化，
# 两卡分置：tts_engine 独占一卡 + preprocessing/vocoder 共置一卡）。
# 8320 = supervisor（常驻，/generate 转发 + 空闲卸载 + 注册表心跳）；
# 8321 = sgl-omni 本体（懒加载，由 supervisor 拉起/卸载，空闲释放两张整卡）。
DRAMA3_HOST = os.environ.get("DRAMA3_HOST", "127.0.0.1")
DRAMA3_SUPERVISOR_PORT = _catalog.env_field(
    "drama3", "sidecar_port", "DRAMA3_SIDECAR_PORT")
DRAMA3_BODY_PORT = _catalog.port("drama3")

# Ming-3.0-tts 独立服务（蚂蚁 inclusionAI，MIT；0.5B 七模式 TTS：克隆/音色设计/
# 指令/情感/方言/内置音色/基础属性，44.1kHz 输出）。独立 venv（envs/Ming-3.0-tts/.venv，
# Python 3.11 + torch 2.6.0 + pynini），supervisor/worker 子进程隔离（同 YuE 模式）。
MINGTTS_HOST = _catalog.host("mingtts")
MINGTTS_PORT = _catalog.port("mingtts")

# Higgs TTS 3 懒加载监管服务（Boson AI，4B Qwen3 backbone，102 语言，
# 行内控制 token：21 情绪/3 风格/9 音效/韵律；研究与非商用许可）。
# 经 SGLang-Omni 服务化（与 drama3 共用 envs/sglang-omni venv），单卡懒加载
# （~21GB；首次冷启动 ~13 分钟——triton autotune + CUDA graph capture）。
# 8324 = supervisor（常驻，/generate 转发 + 空闲卸载 + 注册表心跳）；
# 8325 = sgl-omni 本体（懒加载，由 supervisor 拉起/卸载，空闲释放整卡）。
HIGGS_HOST = os.environ.get("HIGGS_HOST", "127.0.0.1")
HIGGS_SUPERVISOR_PORT = _catalog.env_field(
    "higgs", "sidecar_port", "HIGGS_SIDECAR_PORT")
HIGGS_BODY_PORT = _catalog.port("higgs")

# ACE-Music V1 Flash 懒加载监管服务（TimeDomain，2026-12 发布；looped
# Qwen3.5-2B + DiT + 音频解码器，歌词→48kHz 立体声整曲；WildSongBench
# 开源榜第一 6.582，压过 YuE2 的 6.494）。原生服务为 Rust 二进制 + 独立
# uv venv（envs/acemusic/src/.venv），supervisor 接管生命周期：
# 懒加载选卡（≥18GB）→ 注入缓存重定向环境变量拉起 serve → 空闲 900s 卸载。
# 8326 = supervisor（常驻，/generate 长任务 + 空闲卸载 + 注册表心跳）；
# 8327 = acemusic serve 本体（懒加载，由 supervisor 拉起/杀进程树，空闲释放整卡）。
ACEMUSIC_HOST = os.environ.get("ACEMUSIC_HOST", "127.0.0.1")
ACEMUSIC_SUPERVISOR_PORT = _catalog.field("acemusic", "sidecar_port")
ACEMUSIC_BODY_PORT = _catalog.port("acemusic")

# 日志配置
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")
LOG_MAX_SIZE = int(os.environ.get("LOG_MAX_SIZE", "50"))
LOG_BACKUP_COUNT = int(os.environ.get("LOG_BACKUP_COUNT", "5"))

# ========== 路径配置 ==========
# 项目根目录（可通过环境变量覆盖）
PROJECT_ROOT = os.environ.get("PROJECT_ROOT", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

def get_env_path(key, default_relative):
    """获取路径配置：优先使用环境变量，否则使用相对于 PROJECT_ROOT 的路径"""
    env_val = os.environ.get(key)
    if env_val:
        return env_val if os.path.isabs(env_val) else os.path.join(PROJECT_ROOT, env_val)
    return os.path.join(PROJECT_ROOT, default_relative)

# ========== HuggingFace 缓存配置 ==========
# 可通过环境变量 HF_HOME / HUGGINGFACE_HUB_CACHE 覆盖
HF_CACHE_PATH = get_env_path("HF_HOME", "models/hf_cache")
if not os.environ.get("HF_HOME"):
    os.environ['HF_HOME'] = HF_CACHE_PATH
if not os.environ.get("HUGGINGFACE_HUB_CACHE"):
    os.environ['HUGGINGFACE_HUB_CACHE'] = HF_CACHE_PATH
if not os.environ.get("TRANSFORMERS_CACHE"):
    os.environ['TRANSFORMERS_CACHE'] = get_env_path("TRANSFORMERS_CACHE", "models/transformers_cache")

if os.path.exists(os.environ.get('HF_HOME', '')):
    print(f"[配置] 使用 HF 缓存: {os.environ['HF_HOME']}")

# 离线模式
if os.environ.get('TRANSFORMERS_OFFLINE') == '1' or os.environ.get('HF_HUB_OFFLINE') == '1':
    print("[离线部署] 检测到离线模式环境变量，禁用HuggingFace在线访问")
    os.environ['HF_HUB_OFFLINE'] = '1'
    os.environ['HF_DATASETS_OFFLINE'] = '1'
    os.environ['TRANSFORMERS_OFFLINE'] = '1'
    os.environ['HF_HUB_DISABLE_DOWNLOADS'] = '1'

# ========== 目录配置 ==========
MODELS_DIR = get_env_path("MODELS_DIR", "models")
OUTPUTS_DIR = get_env_path("OUTPUTS_DIR", "outputs")
LOGS_DIR = get_env_path("LOGS_DIR", "logs")
SPEAKERS_DIR = get_env_path("SPEAKERS_DIR", "speakers")
UPLOADS_DIR = get_env_path("UPLOADS_DIR", "uploads")
ALGORITHMS_DIR = get_env_path("ALGORITHMS_DIR", "algorithms")

SPEAKERS_DB_FILE = os.path.join(SPEAKERS_DIR, "speakers_db.json")

# ========== 音频内容校验配置（需求2）==========
# 新生成音频写入后用 wenet ASR 识别并与输入文本比对相似度，低于阈值则删除。
# 通过环境变量 AUDIO_VERIFY_ENABLED / AUDIO_VERIFY_THRESHOLD 覆盖。
AUDIO_VERIFY_ENABLED = os.environ.get("AUDIO_VERIFY_ENABLED", "1") == "1"
# 全局阈值：wenet(wenetspeech) 是普通话 ASR，跑在 CPU 上对合成音有一定错字率，
# 0.6 过严会误杀合格语音，下调到 0.5。
AUDIO_VERIFY_THRESHOLD = float(os.environ.get("AUDIO_VERIFY_THRESHOLD", "0.5"))
# instruct 模式专用阈值：instruct（含方言指令）发音风格由指令控制，
# 普通话 ASR 无法正确识别方言/风格化发音，用普通话基准强校必然误杀。
# 故 instruct 模式大幅放宽到 0.3（仅拦截明显生成错误，不卡发音差异）。
AUDIO_VERIFY_INSTRUCT_THRESHOLD = float(os.environ.get("AUDIO_VERIFY_INSTRUCT_THRESHOLD", "0.3"))

# ========== 模型文件路径配置 ==========
MODEL_PATHS = {
    'qwen3tts': os.path.join(MODELS_DIR, 'Qwen3-TTS'),
    'voxcpm': os.path.join(MODELS_DIR, 'VoxCPM'),
    'omnivoice': os.path.join(MODELS_DIR, 'OmniVoice'),
    'fireredtts2': os.path.join(ALGORITHMS_DIR, 'FireRedTTS2', 'pretrained_models'),
    'fireredtts3': os.path.join(MODELS_DIR, 'fireredtts'),
    'pilottts': os.path.join(MODELS_DIR, 'PilotTTS'),
    'dotstts': os.path.join(MODELS_DIR, 'dotstts'),
    'fishspeech': os.path.join(MODELS_DIR, 'Fish-Speech'),
    'indextts': os.path.join(MODELS_DIR, 'IndexTTS'),
}

# ========== 算法路径配置 ==========
ALGORITHM_PATHS = {
    'chattts': os.path.join(ALGORITHMS_DIR, 'ChatTTS'),
    'cosyvoice': os.path.join(ALGORITHMS_DIR, 'CosyVoice'),
    'matchatts': os.path.join(ALGORITHMS_DIR, 'CosyVoice', 'third_party', 'Matcha-TTS'),
    'openvoice': os.path.join(ALGORITHMS_DIR, 'OpenVoice'),
    'qwen3tts': os.path.join(ALGORITHMS_DIR, 'Qwen3-TTS'),
    'gptsovits': os.path.join(ALGORITHMS_DIR, 'GPT-SoVITS'),
    'gptsovits_module': os.path.join(ALGORITHMS_DIR, 'GPT-SoVITS', 'GPT_SoVITS'),
    'f5tts': os.path.join(ALGORITHMS_DIR, 'F5-TTS', 'src'),
    'voxcpm': os.path.join(ALGORITHMS_DIR, 'VoxCPM', 'src'),
    'indextts': os.path.join(ALGORITHMS_DIR, 'IndexTTS'),
    'fireredtts2': os.path.join(ALGORITHMS_DIR, 'FireRedTTS2'),
    'fireredtts3': os.path.join(ALGORITHMS_DIR, 'FireRedTTS3'),
    'omnivoice': os.path.join(ALGORITHMS_DIR, 'OmniVoice'),
    'pilottts': os.path.join(ALGORITHMS_DIR, 'PilotTTS'),
    'pilottts_third_party': os.path.join(ALGORITHMS_DIR, 'PilotTTS', 'third_party'),
    'pilottts_matcha': os.path.join(ALGORITHMS_DIR, 'PilotTTS', 'third_party', 'Matcha-TTS'),
    'dotstts': os.path.join(ALGORITHMS_DIR, 'dotstts'),
    'dotstts_src': os.path.join(ALGORITHMS_DIR, 'dotstts', 'src'),
    'fishspeech': os.path.join(ALGORITHMS_DIR, 'Fish-Speech'),
}

# ========== F5-TTS 默认参考音频 ==========
DEFAULT_F5TTS_REF_ZH = os.path.join(ALGORITHMS_DIR, "F5-TTS", "refs", "default_zh.wav")
DEFAULT_F5TTS_REF_EN = os.path.join(ALGORITHMS_DIR, "F5-TTS", "refs", "default_en.wav")
DEFAULT_F5TTS_TEXT_ZH = "在一无所知的世界里，只有不停地走下去，才会知道出路在哪里。"
DEFAULT_F5TTS_TEXT_EN = "In a world where nothing is known, one must keep walking to find the way out."

# ========== CAS 认证配置 ==========
# 内网部署，用公司 CAS 账号（tplogin.tp-link.com.cn）统一登录。
# 采用「代理验密码」方案：本系统拿到用户名密码后自己模拟浏览器向 CAS /login 提交一次，
# 依据响应 set-cookie 是否含 TGC 判定密码对错，对则签发本系统自有 JWT。无需 CAS 系统注册。
# 详见 cas-auth-integration-guide.md。
CAS_ENABLED = os.environ.get("VERSTTS_CAS_ENABLED", "true").lower() == "true"
CAS_SERVER_URL = os.environ.get("VERSTTS_CAS_SERVER_URL", "https://tplogin.tp-link.com.cn")
# JWT 签名密钥——生产环境必须通过 VERSTTS_JWT_SECRET_KEY 注入随机长串。
# 安全要求：禁止使用任何源码内硬编码兜底默认值。该默认值一旦随仓库公开，攻击者即可
# 用其伪造/篡改任意用户（含管理员）的 JWT 绕过鉴权。故未配置或仍为已知默认值时直接拒绝启动，
# 避免遗漏注入环境变量导致以公开弱密钥签名。
# 注意：不能用 `or` 兜底——启动脚本若显式 export 空串（"${VAR:-}"），`or` 会击穿回退默认值，
# 导致 PyJWT 因密钥为空抛 InvalidKeyError（登录 500，前端误报「用户名或密码错误」）。
_JWT_SECRET = os.environ.get("VERSTTS_JWT_SECRET_KEY")
if not _JWT_SECRET or _JWT_SECRET == "versTTS-secret-key-change-in-production":
    raise RuntimeError(
        "VERSTTS_JWT_SECRET_KEY 未设置或仍为公开默认值，拒绝启动："
        "必须注入随机长串 JWT 签名密钥，禁止使用源码内默认值"
    )
JWT_SECRET_KEY = _JWT_SECRET
JWT_EXPIRE_MINUTES = int(os.environ.get("VERSTTS_JWT_EXPIRE_MINUTES", "1440"))  # 24h，避免频繁重登录
# 管理员邮箱白名单（逗号分隔）。所有员工可登录，仅此名单内邮箱具备管理权限。
ADMIN_EMAILS = os.environ.get("VERSTTS_ADMIN_EMAILS", "")


def admin_email_set() -> set:
    """管理员邮箱白名单集合（去空白、小写）。空串返回空集合。大小写不敏感匹配。"""
    raw = ADMIN_EMAILS or ""
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


# ========== 全局模型缓存 ==========
models = {}


def setup_algorithm_paths():
    """设置算法模块的系统路径"""
    for path in [
        ALGORITHM_PATHS['chattts'],
        ALGORITHM_PATHS['cosyvoice'],
        ALGORITHM_PATHS['matchatts'],
        ALGORITHM_PATHS['openvoice'],
        ALGORITHM_PATHS['qwen3tts'],
        ALGORITHM_PATHS['gptsovits'],
        ALGORITHM_PATHS['gptsovits_module'],
    ]:
        if path not in sys.path:
            sys.path.insert(0, path)
    
    f5tts_path = ALGORITHM_PATHS['f5tts']
    if f5tts_path not in sys.path:
        sys.path.insert(0, f5tts_path)

    # PilotTTS 需要 third_party 和 Matcha-TTS 在 sys.path 最前面
    for pp in [ALGORITHM_PATHS.get('pilottts_third_party'), ALGORITHM_PATHS.get('pilottts_matcha')]:
        if pp and pp not in sys.path:
            sys.path.insert(0, pp)


def ensure_directories():
    """确保必要的目录存在"""
    for dir_path in [SPEAKERS_DIR, OUTPUTS_DIR, UPLOADS_DIR, LOGS_DIR, MODELS_DIR]:
        os.makedirs(dir_path, exist_ok=True)
