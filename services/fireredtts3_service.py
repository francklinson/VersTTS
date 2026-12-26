#!/usr/bin/env python3
"""
FireRedTTS3 独立服务
使用 transformers 5.x，运行在独立端口上（默认 8305）。
启动方式: nohup python fireredtts3_service.py > logs/services/fireredtts3.log.stdout 2>&1 &
日志文件: logs/services/fireredtts3.log

FireRedTTS3 有两个不共享权重的模型：
  - Base     : 24 语种 + 21 中文方言零样本声音克隆
  - Instruct : 音色设计(voice_design) + 语义编辑(semantic_edit) + 声学编辑(acoustic_edit)
采用「懒加载 + 按需切换」：默认不加载，请求到达时按 mode 加载对应模型；
切换时卸载另一个模型释放显存（同卡互斥，单卡 ~10GB）。
"""

import sys
import os

# 在导入任何模块之前，设置 transformers 5.x 路径（与 OmniVoice 同构）
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)  # 服务脚本在 services/ 下，需手工把项目根加入 sys.path

TRANSFORMERS5_PATH = os.path.join(PROJECT_ROOT, "lib", "transformers5")
sys.path.insert(0, TRANSFORMERS5_PATH)

import time
import traceback
import asyncio
import gc
import threading
import torch
import torchaudio
import soundfile as sf
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from contextlib import asynccontextmanager
from typing import Optional
import logging

# ========== 日志配置（统一走 backend.logger_config）==========
from backend.logger_config import setup_service_logger, SERVICES_LOG_DIR
logger = setup_service_logger(
    "fireredtts3_service",
    os.path.join(SERVICES_LOG_DIR, 'fireredtts3.log'),
)

# 添加 FireRedTTS3 算法路径
ALGORITHMS_PATH = os.path.join(PROJECT_ROOT, "algorithms", "FireRedTTS3")
if ALGORITHMS_PATH not in sys.path:
    sys.path.insert(0, ALGORITHMS_PATH)

from fireredtts3.core import FireRedTTS3, FireRedTTS3Instruct

# 全局模型：base / instruct 两个实例，按需加载、互斥切换
_models = {"base": None, "instruct": None}
_active_kind = None
last_used_time = None
_gpu_id = None
_main_service_url = None
# 加载+推理串行锁：load_model() 同步阻塞，直接在 async handler 中执行会阻塞事件循环，
# 导致并发 /health 健康检查超时（误报"服务未启动"）。用线程锁串行化「加载+推理」临界区，
# 整体放入 executor，事件循环不被阻塞。
_infer_lock = threading.Lock()

# 模型路径：优先使用环境变量 MODELS_DIR，否则使用相对于脚本的路径
# 子进程隔离改造（见文件尾 supervisor 入口）：worker 进程由 supervisor 经
# CUDA_VISIBLE_DEVICES=<选中卡> 拉起，进程内唯一可见卡即选中的卡。
IS_WORKER = "--worker" in sys.argv
MODELS_DIR = os.environ.get("MODELS_DIR", os.path.join(PROJECT_ROOT, "models"))
if not os.path.isabs(MODELS_DIR):
    MODELS_DIR = os.path.join(PROJECT_ROOT, MODELS_DIR)
MODEL_PATH = os.path.join(MODELS_DIR, "fireredtts")

# ========== 空闲超时配置 ==========
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "900"))   # 默认 15 分钟
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))

# mode → 所需模型 kind
_MODE_TO_KIND = {
    "clone": "base",
    "voice_design": "instruct",
    "semantic_edit": "instruct",
    "acoustic_edit": "instruct",
}

# ========== 语种归一化 ==========
# 底层 generate() 用 f'<|{language}|>' 拼 lang_tag，必须在 MULTI_LANG_TAGS+MULTI_DIALECT_TAGS 内，
# 否则 assert 失败（如传入 "zh" → "<|zh|>" 非法）。各调用方传入的 language 形态不一：
#   - 单条即时路由已映射成 "Chinese"/"ZH_Anhui" 等
#   - 任务队列/批量路径直接透传，可能出现 ISO 短码("zh"/"en")、中文("中文")、"auto"、空串
# 这里在服务入口统一归一化，避免任一调用方漏映射就崩。
_LANG_NAME_TAGS = [
    "Chinese", "English", "Cantonese", "Japanese", "Korean", "Spanish",
    "French", "Russian", "Arabic", "Turkish", "Indonesian", "Portuguese",
    "Italian", "Dutch", "Vietnamese", "German", "Ukrainian", "Thai",
    "Polish", "Romanian", "Greek", "Czech", "Finnish", "Hindi",
]
_DIALECT_TAGS = [
    "ZH_Anhui", "ZH_Fujian", "ZH_Gansu", "ZH_Guizhou", "ZH_Hebei", "ZH_Henan",
    "ZH_Hubei", "ZH_Hunan", "ZH_Jiangxi", "ZH_Liaoning", "ZH_Minnan", "ZH_Ningxia",
    "ZH_Shaanxi", "ZH_Shandong", "ZH_Shanghai", "ZH_Shanxi", "ZH_Sichuan", "ZH_Tianjin",
    "ZH_Wenzhou", "ZH_Wu", "ZH_Yunnan",
]
_VALID_LANGS = set(_LANG_NAME_TAGS + _DIALECT_TAGS)
# ISO 639-1 短码 / 中文别名 → FireRedTTS3 语种名
_LANG_ALIASES = {
    "zh": "Chinese", "zh-cn": "Chinese", "zh_cn": "Chinese", "中文": "Chinese", "汉语": "Chinese",
    "en": "English", "en-us": "English", "en_us": "English", "英语": "English",
    "yue": "Cantonese", "粤语": "Cantonese", "广东话": "Cantonese",
    "ja": "Japanese", "日语": "Japanese",
    "ko": "Korean", "韩语": "Korean", "朝鲜语": "Korean",
    "es": "Spanish", "西班牙语": "Spanish",
    "fr": "French", "法语": "French",
    "ru": "Russian", "俄语": "Russian",
    "ar": "Arabic", "阿拉伯语": "Arabic",
    "tr": "Turkish", "土耳其语": "Turkish",
    "id": "Indonesian", "印尼语": "Indonesian", "印度尼西亚语": "Indonesian",
    "pt": "Portuguese", "葡萄牙语": "Portuguese",
    "it": "Italian", "意大利语": "Italian",
    "nl": "Dutch", "荷兰语": "Dutch",
    "vi": "Vietnamese", "越南语": "Vietnamese",
    "de": "German", "德语": "German",
    "uk": "Ukrainian", "乌克兰语": "Ukrainian",
    "th": "Thai", "泰语": "Thai",
    "pl": "Polish", "波兰语": "Polish",
    "ro": "Romanian", "罗马尼亚语": "Romanian",
    "el": "Greek", "希腊语": "Greek",
    "cs": "Czech", "捷克语": "Czech",
    "fi": "Finnish", "芬兰语": "Finnish",
    "hi": "Hindi", "印地语": "Hindi",
}


def _normalize_language(language):
    """把各调用方传入的 language 归一化为底层可接受的语种名，或 None（自动判定）。

    - None / 空串 / "auto" / "自动" → None（交给 core.py 自动检测）
    - 已是合法语种名（Chinese / ZH_Anhui …）→ 原样返回
    - ISO 短码或中文别名（zh / 中文 …）→ 映射到对应语种名
    - 仍无法识别 → 回退 None（自动判定），宁可自动检测也不要 assert 崩溃
    """
    if not language:
        return None
    lang = str(language).strip()
    if not lang or lang.lower() in ("auto", "自动", "自动判定", "null", "none"):
        return None
    # 已是合法值（含方言）
    if lang in _VALID_LANGS:
        return lang
    # 别名表（大小写不敏感）
    mapped = _LANG_ALIASES.get(lang.lower()) or _LANG_ALIASES.get(lang)
    if mapped:
        return mapped
    # 仍未识别：回退自动判定，避免底层 assert 崩溃
    logger.warning(f"【FireRedTTS3】未识别的 language={language!r}，回退自动判定")
    return None


def unload_model(kind: Optional[str] = None):
    """卸载模型，释放显存。kind=None 卸载全部。

    与推理互斥：在 _infer_lock 保护下卸载，避免空闲检查/手动卸载与正在进行的
    推理并发操作同一模型实例导致 CUDA 竞态（推理线程访问已释放张量而崩溃）。"""
    global last_used_time, _active_kind
    with _infer_lock:
        targets = ["base", "instruct"] if kind is None else [kind]
        unloaded = False
        for k in targets:
            if _models[k] is not None:
                logger.info(f"【FireRedTTS3服务】正在卸载 {k} 模型...")
                _models[k] = None
                unloaded = True
        # 早退陷阱修复：无模型可卸也执行缓存清扫（僵尸缓存自愈）
        if unloaded:
            if _models["base"] is None and _models["instruct"] is None:
                _active_kind = None
                last_used_time = None
        from backend.core.gpu_picker import purge_gpu_caches
        purge_gpu_caches()


def _touch_last_used():
    global last_used_time
    last_used_time = time.time()


def _request_eviction_from_main_service(needed_mb: int):
    try:
        import requests
        logger.info(f"【FireRedTTS3服务】请求主服务释放 {needed_mb}MB 显存 (GPU: {_gpu_id})")
        resp = requests.post(
            f"{_main_service_url}/services/evict",
            json={"gpu_id": _gpu_id, "exclude_service": "fireredtts3", "needed_mb": needed_mb},
            timeout=30, verify=False,
        )
        if resp.status_code == 200:
            evicted = resp.json().get("evicted_services", [])
            logger.info(f"【FireRedTTS3服务】主服务已驱逐: {evicted}")
            return True
        return False
    except Exception as e:
        logger.error(f"【FireRedTTS3服务】OOM驱逐请求失败: {e}")
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _gpu_id, _main_service_url
    _gpu_id = os.environ.get("GPU_ID", "0")
    main_host = os.environ.get("MAIN_HOST", "127.0.0.1")
    main_port = os.environ.get("MAIN_PORT", "8006")
    main_scheme = os.environ.get("MAIN_SCHEME", "https")
    _main_service_url = f"{main_scheme}://{main_host}:{main_port}"

    # app 仅在 worker 模式下运行（supervisor 模式跑 supervisor_app，见文件尾）。
    # 注册/心跳/空闲卸载全由 supervisor 负责：进程被杀即卸载；也不向主服务
    # 注册，否则与 supervisor 心跳撞同一 service_id，字段互相覆盖。
    yield
    unload_model()


app = FastAPI(title="FireRedTTS3 独立服务", lifespan=lifespan)


def load_model(kind: str):
    """加载 Base 或 Instruct 模型，带按需切换与 OOM 换卡/驱逐重试。

    kind ∈ {"base", "instruct"}
    """
    global _active_kind, _gpu_id
    if kind not in ("base", "instruct"):
        raise ValueError(f"unknown model kind: {kind}")

    if _models[kind] is not None:
        _touch_last_used()
        _active_kind = kind
        return

    logger.info(f"【FireRedTTS3服务】正在加载 {kind} 模型: {MODEL_PATH}")
    is_offline = os.environ.get('TRANSFORMERS_OFFLINE') == '1'
    if is_offline:
        os.environ['HF_HUB_OFFLINE'] = '1'

    # 同卡互斥：加载前卸载另一个模型释放显存
    other = "instruct" if kind == "base" else "base"
    if _models[other] is not None:
        logger.info(f"【FireRedTTS3服务】切换模型：卸载 {other} 以腾出显存")
        _models[other] = None
        _active_kind = None
        from backend.core.gpu_picker import purge_gpu_caches
        purge_gpu_caches()

    max_retries = 3
    failed_gpus = set()
    for attempt in range(max_retries):
        try:
            # 每次尝试前重新选卡（外部进程可能占满原卡；懒加载单模型 ~10GB）
            if IS_WORKER:
                # worker：卡由 supervisor 选定并经 CUDA_VISIBLE_DEVICES 注入，
                # 进程内唯一可见卡即选中卡，不再自行选卡
                _gpu_id = os.environ.get("GPU_ID", "0")
            else:
                from backend.core.gpu_picker import ensure_gpu_for_load
                new_gpu = ensure_gpu_for_load("fireredtts3", 12000, exclude=failed_gpus)
                if new_gpu is None:
                    raise RuntimeError("所有候选 GPU 显存不足（≥12000MB），无法加载模型")
                _gpu_id = str(new_gpu)

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                torch.cuda.synchronize()
                logger.info(f"【FireRedTTS3服务】已清理GPU缓存，尝试 {attempt + 1}/{max_retries}")

            # use_fasttext=False: lid.176.ftz 未下载，避免初始化失败；
            # detect_language 会回退到正则启发式（CJK→Chinese, kana→Japanese, else English）。
            # use_llm_tn=False: 无 LLM TN API，走 wetext(中英) + 基础清洗。
            if kind == "base":
                _models["base"] = FireRedTTS3(
                    MODEL_PATH,
                    use_wetext=True,
                    use_llm_tn=False,
                    use_fasttext=False,
                )
            else:
                _models["instruct"] = FireRedTTS3Instruct(
                    MODEL_PATH,
                    use_wetext=True,
                    use_llm_tn=False,
                    use_fasttext=False,
                )
            _active_kind = kind
            _touch_last_used()
            logger.info(f"【FireRedTTS3服务】{kind} 模型加载完成 | GPU: {_gpu_id}")
            return

        except RuntimeError as e:
            failed_gpus.add(int(_gpu_id))
            if ("CUDA" in str(e) or "out of memory" in str(e).lower()) and attempt < max_retries - 1:
                logger.warning(f"【FireRedTTS3服务】GPU OOM，尝试驱逐其他模型后换卡重试... ({attempt + 1}/{max_retries})")
                _request_eviction_from_main_service(needed_mb=11000)
                time.sleep(3)
            else:
                raise

    raise RuntimeError(f"{kind} 模型加载失败，已重试 {max_retries} 次")


def _load_audio(path: str):
    """读取音频文件，返回 (waveform[1,T], sr)，转 mono。"""
    audio, sr = torchaudio.load(path)
    if audio.dim() > 1 and audio.shape[0] > 1:
        audio = audio[:1]  # mono
    return audio, sr


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "base_loaded": _models["base"] is not None,
        "instruct_loaded": _models["instruct"] is not None,
        "model_loaded": _models.get(_active_kind) is not None if _active_kind else False,
        "active_kind": _active_kind,
        "last_used_time": last_used_time,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


@app.post("/tts")
async def tts(
    text: str = Form(...),
    mode: str = Form("clone"),
    # 克隆参考音频（文件路径，由主服务落地后传入）
    ref_audio: Optional[str] = Form(None),
    ref_text: Optional[str] = Form(None),
    # 音色设计 / 编辑指令
    voice_design_prompt: Optional[str] = Form(None),
    edit_instruction: Optional[str] = Form(None),
    # 编辑输入音频（文件路径）
    edit_audio: Optional[str] = Form(None),
    # 语种（clone 用，None=自动判定）
    language: Optional[str] = Form(None),
    # 推理参数
    n_timesteps: int = Form(10),
    inference_cfg: float = Form(2.0),
    seed: int = Form(1234),
    stop_threshold: float = Form(0.5),
    cross_fade_ms: float = Form(50.0),
):
    """FireRedTTS3 合成 —— 按 mode 分派到 Base/Instruct 的对应方法。"""
    import time as _time
    _t0 = _time.time()

    if mode not in _MODE_TO_KIND:
        raise HTTPException(status_code=400, detail=f"不支持的模式: {mode}（clone/voice_design/semantic_edit/acoustic_edit）")

    kind = _MODE_TO_KIND[mode]

    # 语种归一化：各调用方传入形态不一（短码/中文/已映射名/auto），统一处理
    # 避免 "zh" 这类值直达底层 assert 崩溃。None 表示自动判定。
    language = _normalize_language(language)

    try:
        logger.info(f"【FireRedTTS3 请求】模式: {mode} | 模型: {kind} | 文本: {text[:50]}... | "
                    f"steps={n_timesteps} cfg={inference_cfg} seed={seed}")

        loop = asyncio.get_running_loop()

        def _load_and_generate():
            # set_device 线程局部：工作线程默认设备是 cuda:0，先对齐到选卡线程选中的卡
            from backend.core.gpu_picker import apply_picked_device
            apply_picked_device()
            with _infer_lock:
                _lt0 = _time.time()
                load_model(kind)
                _load_dur = _time.time() - _lt0
                _touch_last_used()
                _gt0 = _time.time()

                gen_text = None
                if mode == "clone":
                    if not ref_audio or not os.path.exists(ref_audio):
                        raise ValueError(f"clone 模式需要参考音频: {ref_audio}")
                    prompt_audio, prompt_sr = _load_audio(ref_audio)
                    m = _models["base"]
                    audio, sr = m.generate(
                        language=language,
                        prompt_text=ref_text or "",
                        prompt_audio=prompt_audio,
                        prompt_audio_sr=prompt_sr,
                        text=text,
                        stop_threshold=stop_threshold,
                        n_timesteps=n_timesteps,
                        inference_cfg=inference_cfg,
                        seed=seed,
                        cross_fade_ms=cross_fade_ms,
                    )

                elif mode == "voice_design":
                    if not voice_design_prompt:
                        raise ValueError("voice_design 模式需要 voice_design_prompt")
                    m = _models["instruct"]
                    audio, sr, gen_text = m.generate_voice_design(
                        instruction=voice_design_prompt,
                        text=text,
                        language=language,
                        n_timesteps=n_timesteps,
                        inference_cfg=inference_cfg,
                        seed=seed,
                        cross_fade_ms=cross_fade_ms,
                    )

                elif mode == "semantic_edit":
                    if not edit_audio or not os.path.exists(edit_audio):
                        raise ValueError(f"semantic_edit 模式需要编辑输入音频: {edit_audio}")
                    if not edit_instruction:
                        raise ValueError("semantic_edit 模式需要 edit_instruction")
                    audio_in, audio_in_sr = _load_audio(edit_audio)
                    m = _models["instruct"]
                    audio, sr, gen_text = m.generate_semantic_edit(
                        instruction=edit_instruction,
                        audio_in=audio_in,
                        audio_in_sr=audio_in_sr,
                        n_timesteps=n_timesteps,
                        inference_cfg=inference_cfg,
                        seed=seed,
                    )

                else:  # acoustic_edit
                    if not edit_audio or not os.path.exists(edit_audio):
                        raise ValueError(f"acoustic_edit 模式需要编辑输入音频: {edit_audio}")
                    if not edit_instruction:
                        raise ValueError("acoustic_edit 模式需要 edit_instruction")
                    audio_in, audio_in_sr = _load_audio(edit_audio)
                    m = _models["instruct"]
                    audio, sr = m.generate_acoustic_edit(
                        instruction=edit_instruction,
                        audio_in=audio_in,
                        audio_in_sr=audio_in_sr,
                        n_timesteps=n_timesteps,
                        inference_cfg=inference_cfg,
                        seed=seed,
                    )

                _gen_dur = _time.time() - _gt0
                # 移至 CPU 后保存
                if hasattr(audio, 'cpu'):
                    audio = audio.cpu()
                return audio, sr, gen_text, _load_dur, _gen_dur

        audio, sr, gen_text, _load_dur, _gen_dur = await loop.run_in_executor(None, _load_and_generate)
        _t_gen_end = _time.time()

        # 保存临时文件
        timestamp = int(time.time() * 1000)
        output_path = f"/tmp/fireredtts3_{timestamp}.wav"
        # torchaudio 保存（audio 形状 (1, T)）
        if hasattr(audio, 'numpy'):
            torchaudio.save(output_path, audio, sr)
        else:
            sf.write(output_path, audio, samplerate=sr)
        _t_save_end = _time.time()

        logger.info(f"【FireRedTTS3 完成】路径: {output_path} | 加载={_load_dur:.2f}s 推理={_gen_dur:.2f}s "
                    f"保存={(_t_save_end - _t_gen_end):.2f}s 总={(_t_save_end - _t0):.2f}s")

        result = {"success": True, "audio_path": output_path, "sample_rate": sr}
        if gen_text:
            result["gen_text"] = gen_text
        return result

    except ValueError as e:
        logger.error(f"【FireRedTTS3 参数错误】{e}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"【FireRedTTS3 异常】{type(e).__name__}: {e}")
        logger.error(f"【错误堆栈】\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {str(e)}")


@app.post("/model/load")
async def model_load(kind: str = Form("base")):
    # load_model() 同步阻塞（CUDA 初始化、权重大量加载），直接在 async handler 中
    # 执行会冻结事件循环，期间 /health、/tts 等所有请求超时，主服务会误判本服务未
    # 启动而驱逐/重启。故放入线程池执行并复用 _infer_lock，与 /tts 推理路径一致。
    loop = asyncio.get_running_loop()

    def _sync_load():
        with _infer_lock:
            load_model(kind)

    try:
        await loop.run_in_executor(None, _sync_load)
        return {"success": True, "kind": kind}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/model/unload")
async def model_unload(kind: Optional[str] = Form(None)):
    if _models["base"] is None and _models["instruct"] is None:
        return {"success": True, "message": "无模型加载"}
    # unload_model 含 gc.collect()+empty_cache，同样放入线程池避免阻塞事件循环
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, unload_model, kind)
    return {"success": True, "message": f"已卸载 {kind or '全部'} 模型"}


@app.get("/model/status")
async def model_status():
    from backend.core.gpu_picker import query_self_vram_mb
    vram_mb = query_self_vram_mb()
    idle_seconds = int(time.time() - last_used_time) if last_used_time else None
    return {
        "service_id": "fireredtts3",
        "base_loaded": _models["base"] is not None,
        "instruct_loaded": _models["instruct"] is not None,
        "active_kind": _active_kind,
        "vram_used_mb": vram_mb,
        "last_used_time": last_used_time,
        "idle_seconds": idle_seconds,
        "idle_timeout": IDLE_TIMEOUT,
        "gpu_id": _gpu_id,
    }


if __name__ == "__main__":
    import uvicorn

    if IS_WORKER:
        # worker：全部业务逻辑已在上方定义完毕，直接起服务
        host = os.environ.get("FIREREDTTS3_HOST", "127.0.0.1")
        port = int(os.environ.get("WORKER_PORT", "8400"))
        logger.info(f"【fireredtts3 worker】启动 | {host}:{port}")
        uvicorn.run(app, host=host, port=port)
    else:
        # ============================================================================
        # 子进程隔离改造（fcosyvoice 模式）：
        #   默认入口 = supervisor（对外端口不变，不碰 CUDA，~0 显存），
        #              懒加载时选卡 + spawn worker（动态端口），
        #              空闲超时杀 worker——CUDA 上下文随进程彻底归零。
        # ============================================================================
        from backend.core.service_supervisor import WorkerProc, build_supervisor_app

        worker = WorkerProc(
            service_name="fireredtts3",
            script_path=os.path.abspath(__file__),
            needed_mb=12000,
            logger=logger,
        )
        supervisor_app = build_supervisor_app(
            worker,
            proxy_paths=["/tts"],
            idle_timeout=IDLE_TIMEOUT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
        )
        os.environ.setdefault("SUPERVISOR_PORT", os.environ.get("FIREREDTTS3_PORT", "8305"))
        host = os.environ.get("FIREREDTTS3_HOST", "127.0.0.1")
        port = int(os.environ.get("FIREREDTTS3_PORT", "8305"))
        logger.info(f"【fireredtts3 supervisor】启动 | {host}:{port}")
        uvicorn.run(supervisor_app, host=host, port=port)
