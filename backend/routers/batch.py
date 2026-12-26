#!/usr/bin/env python3
"""
批量处理路由
支持批量生成（抽卡模式）和批量下载
"""

import os
import io
import zipfile
import asyncio
from typing import Callable, Optional
import aiohttp
from datetime import datetime
from typing import List, Dict
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, HTTPException, Request, Form
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend.logger_config import system_logger
from backend.batch_processor import batch_processor, BatchJob
from backend.models.schemas import BatchGenerateRequest, BatchGenerateResponse, BatchDownloadRequest
from backend.config import OUTPUTS_DIR
from backend.task_handlers import _generate_meaningful_filename
from backend.core.audio_utils import verify_audio_content
from backend.routers.task_queue import get_user_id

router = APIRouter()

# 并发控制配置
# OmniVoice和CosyVoice是独立HTTP服务，可以有限并行（2个并发）
OMNIVOICE_CONCURRENCY = 2
COSYVOICE_CONCURRENCY = 2
FIREREDTTS3_CONCURRENCY = 2  # FireRedTTS3 独立 HTTP 服务，可有限并行
# 本地GPU模型保持顺序执行（避免爆显存）
GPU_MODEL_CONCURRENCY = 1
GPTSOVITS_CONCURRENCY = 1  # GPT-SoVITS 是 GPU 模型，串行执行

omnivoice_semaphore = asyncio.Semaphore(OMNIVOICE_CONCURRENCY)
cosyvoice_semaphore = asyncio.Semaphore(COSYVOICE_CONCURRENCY)
fireredtts3_semaphore = asyncio.Semaphore(FIREREDTTS3_CONCURRENCY)
pilottts_semaphore = asyncio.Semaphore(GPU_MODEL_CONCURRENCY)  # PilotTTS 是 GPU 模型，串行执行
gptsovits_semaphore = asyncio.Semaphore(GPTSOVITS_CONCURRENCY)  # GPT-SoVITS 是 GPU 模型，串行执行
fishspeech_semaphore = asyncio.Semaphore(GPU_MODEL_CONCURRENCY)  # Fish-Speech 是 GPU 模型，串行执行


def _extract_error_detail(raw: str) -> str:
    """从子服务的错误响应体中提取人话描述。

    子服务（FastAPI）报错体是 {"detail": "..."}；503 显存不足类错误的关键
    信息就在 detail 里。解析失败则截断原文返回，绝不抛异常。
    """
    try:
        import json as _json
        body = _json.loads(raw)
        detail = body.get("detail")
        if isinstance(detail, str) and detail:
            return detail
        if isinstance(detail, dict):  # FastAPI 校验错误列表形态
            msg = detail.get("message") or str(detail)
            return str(msg)
    except Exception:
        pass
    return (raw or "").strip()[:200] or "未知错误"


def _verify_batch_audio(audio_path: str, expected_text: str, model_tag: str,
                        index: int, count: int, threshold: float = None,
                        enabled: bool = None) -> bool:
    """批量生成逐条内容校验（需求2）—— 同步实现。

    与单条路径不同：批量不抛异常（避免中断整批），校验失败时删除该条音频并返回 False，
    调用方据此不把该条计入 audio_urls/audio_files，使其自然被 zip 排除。
    校验关闭/无期望文本/ASR 异常时放行返回 True。

    适用于在 executor 线程中执行的批量（VoxCPM/Qwen3-TTS，本身已脱离事件循环）。
    async 协程中的批量请改用 _verify_batch_audio_async，避免同步 ASR 阻塞事件循环。

    threshold: 相似度阈值，None 时用 config 默认；instruct 等发音受控模式应传更宽松阈值。
    enabled: 显式开关；False 跳过校验（方言/外语发音普通话 ASR 必然误杀时用），None 用 config 默认。
    """
    passed, similarity, asr_text, reason = verify_audio_content(
        audio_path, expected_text, threshold=threshold, enabled=enabled)
    if passed:
        # ASR 异常时 reason 形如 "asr_error:<异常类型>"（见 audio_utils.verify_audio_content），
        # 字面量 "asr_error" 永不命中，改用前缀匹配覆盖真实格式；同时仍以 similarity>=0
        # 屏蔽 ASR 异常（其 similarity 为 -1.0），避免误输出异常日志。
        if not reason.startswith("asr_error") and reason not in ("disabled", "no_expected_text") and similarity >= 0:
            system_logger.info(
                f"【批量校验】{model_tag} 第 {index+1}/{count} 个通过 | 相似度={similarity:.2f} | ASR='{asr_text}'"
            )
        return True
    # 校验失败：删除文件
    try:
        if os.path.exists(audio_path):
            os.remove(audio_path)
    except OSError as e:
        system_logger.warning(f"【批量校验】删除失败 {audio_path}: {e}")
    system_logger.warning(
        f"【批量校验】{model_tag} 第 {index+1}/{count} 个不合格已剔除 | "
        f"相似度={similarity:.2f} | ASR='{asr_text}' | 期望='{expected_text[:30]}'"
    )
    return False


async def _verify_batch_audio_async(audio_path: str, expected_text: str, model_tag: str,
                                    index: int, count: int, threshold: float = None,
                                    enabled: bool = None) -> bool:
    """批量校验的 async 包装：把同步 ASR 推理放到线程池，避免阻塞事件循环。

    供 async 协程中的批量生成（OmniVoice/CosyVoice/PilotTTS/GPT-SoVITS）调用。
    wenet 单例的线程安全由 asr_service 内部的锁保证。

    threshold: 相似度阈值，None 时用 config 默认；instruct 等发音受控模式应传更宽松阈值。
    enabled: 显式开关，False 跳过校验（方言/外语发音时用），None 用 config 默认。
    """
    return await asyncio.to_thread(
        _verify_batch_audio, audio_path, expected_text, model_tag, index, count, threshold, enabled
    )


class BatchTTSRequest(BaseModel):
    """批量 TTS 请求"""
    model: str = Field(default="chattts", description="TTS模型名称")
    tasks: List[dict] = Field(default=[], description="任务列表")


@router.post("/create")
async def create_batch_job(request: BatchTTSRequest):
    """创建批量TTS任务"""
    try:
        job = batch_processor.create_job(request.model, request.tasks)
        system_logger.info(f"【批量处理】创建任务: {job.job_id}, 总任务数: {job.total}")
        return {
            "success": True,
            "job_id": job.job_id,
            "total": job.total,
            "status": job.status
        }
    except Exception as e:
        system_logger.error(f"【批量处理】创建任务失败: {e}")
        raise HTTPException(status_code=500, detail=f"创建批量任务失败: {str(e)}")


@router.get("/{job_id}/status")
async def get_batch_status(job_id: str):
    """获取批量任务状态"""
    job = batch_processor.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    return {
        "job_id": job.job_id,
        "status": job.status,
        "total": job.total,
        "completed": job.completed,
        "failed": job.failed,
        "progress": f"{(job.completed + job.failed) / job.total * 100:.1f}%" if job.total > 0 else "0%"
    }


@router.post("/{job_id}/process")
async def process_batch_job(job_id: str):
    """处理批量TTS任务（简化版，实际实现需要异步处理）"""
    job = batch_processor.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    return {
        "success": True,
        "message": "批量任务已加入处理队列",
        "job_id": job_id
    }


@router.get("/{job_id}/download")
async def download_batch_results(job_id: str):
    """下载批量任务结果ZIP包"""
    try:
        zip_path = batch_processor.create_zip_package(job_id)
        return {
            "success": True,
            "download_url": f"/tts/batch/{job_id}/download/file"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"创建下载包失败: {str(e)}")


@router.get("/{job_id}/results")
async def get_batch_results(job_id: str):
    """获取批量任务详细结果"""
    job = batch_processor.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    return {
        "job_id": job.job_id,
        "status": job.status,
        "tasks": [
            {
                "id": task.id,
                "text": task.text[:100] + "..." if len(task.text) > 100 else task.text,
                "status": task.status,
                "error": task.error
            }
            for task in job.tasks
        ]
    }


# ========== 批量生成（抽卡模式）API ==========

@router.post("/generate")
async def batch_generate(
    request: Request,
    text: str = Form(..., description="要合成的文本"),
    model: str = Form("voxcpm", description="TTS模型名称"),
    mode: str = Form("base", description="生成模式"),
    # 前端 EngineView 发的是 batch_count（2026-10-18 63d3b7d 改名），旧名 count 兼容保留。
    # 两个名字都收不到时才落默认 10——此前只认 count，batch_count 被静默丢弃，
    # 导致无论前端选多少个都固定生成 10 条（CosyVoice3_CPP 批量抽卡实测复现）。
    batch_count: Optional[int] = Form(None, description="生成数量(2-100)，前端字段名"),
    count: Optional[int] = Form(None, description="生成数量(2-100)，兼容旧名"),
    speaker_id: str = Form(None, description="说话人ID"),
    voice_design_prompt: str = Form(None, description="音色设计描述"),
    control_prompt: str = Form(None, description="控制指令"),
    instruct_text: str = Form(None, description="指令文本"),
    speed: float = Form(1.0, description="语速(0.5-2.0)"),
    emotion: str = Form(None, description="情感标签（PilotTTS）"),
    emotion_text: str = Form(None, description="情感描述文本（IndexTTS）"),
    language: str = Form(None, description="语种/方言代码（PilotTTS 方言、FireRedTTS3 语种等；不传则由各模型自行默认或自动判定）"),
):
    """
    批量生成（抽卡模式）- 提交一个批量任务到队列

    支持模型:
    - voxcpm: 基础生成、音色设计、声音克隆、极致克隆
    - qwen3tts: base, voice_clone, custom_voice, voice_design
    - omnivoice: voice_clone, voice_design
    - cosyvoice: zero_shot, instruct, cross_lingual
    - pilottts: voice_clone, emotion, dialect, paralanguage
    - dotstts: tts, voice_clone, instruct
    - fishspeech: voice_clone
    - indextts: voice_clone (需提供 speaker_id 参考音频)
    - breeze: tts_plain, voice_design, voice_clone, voice_direction (经 8317 子服务)
    - fcosyvoice: voice_clone (经 8318 子服务，vLLM 加速 CosyVoice3)
    - mingtts: tts, voice_design, freeform, emotion, dialect, ip, basic (经 8323 子服务)
    - higgs: tts_plain, control, voice_clone (经 8324 supervisor，SGLang-Omni 服务化)
    """
    try:
        from backend.task_queue import task_queue

        # 参数名解析：前端 batch_count 优先，旧名 count 兼容，都缺省时 10
        count = batch_count if batch_count is not None else (count if count is not None else 10)

        # 验证参数
        if count < 2 or count > 100:
            raise HTTPException(status_code=400, detail="生成数量必须在2-100之间")

        if not text or not text.strip():
            raise HTTPException(status_code=400, detail="文本不能为空")

        # 获取用户ID：内网固定 IP 标记归属，与 /tasks/submit 走同一逻辑（get_user_id）
        user_id = get_user_id(request)

        system_logger.info(f"【批量生成】提交到任务队列 | 模型: {model} | 模式: {mode} | 数量: {count}")

        # 构建参数（将 count 放入 params 作为 batch_count）
        params = {
            "speaker_id": speaker_id,
            "voice_design_prompt": voice_design_prompt,
            "control_prompt": control_prompt,
            "instruct_text": instruct_text,
            "speed": speed,
            "emotion": emotion,
            "emotion_text": emotion_text,
            "language": language,
            "batch_count": count
        }
        # 移除None值
        params = {k: v for k, v in params.items() if v is not None}

        # 透传各方案专属参数：与 /tasks/submit 一致，收集已知通用字段外的表单字段，
        # 避免各方案采样参数(indextts 的 temperature/top_p/top_k/emo_alpha 等)被丢弃。
        _known_fields = {
            "text", "model", "mode", "count", "batch_count", "speaker_id",
            "voice_design_prompt", "control_prompt", "instruct_text",
            "speed", "emotion", "emotion_text", "language",
        }
        try:
            extra_form = await request.form()
        except Exception:
            extra_form = {}
        for k, v in extra_form.items():
            if k in _known_fields or k in params:
                continue
            if v is None or str(v).strip() == "":
                continue
            params[k] = v if not isinstance(v, str) else v.strip()

        # 提交一个批量任务到队列
        task = await task_queue.submit_task(
            user_id=user_id,
            model=model,
            mode=mode,
            text=text.strip(),
            params=params,
            priority=0
        )

        system_logger.info(f"【批量生成】已提交批量任务 {task.task_id} 到队列（数量: {count}）")

        return {
            "success": True,
            "message": f"已提交批量生成任务到队列（数量: {count}）",
            "model": model,
            "count": count,
            "task_id": task.task_id,
            "redirect_url": "/app/tasks"
        }

    except HTTPException:
        raise
    except Exception as e:
        system_logger.error(f"【批量生成】错误: {e}")
        raise HTTPException(status_code=500, detail=f"批量生成失败: {str(e)}")


async def _batch_generate_voxcpm(text: str, mode: str, count: int,
                           speaker_id: str = None,
                           voice_design_prompt: str = None,
                           control_prompt: str = None,
                           progress_callback: Callable = None,
                           cancel_check: Callable[[], bool] = None,
                           cfg_value: float = 2.0,
                           inference_timesteps: int = 10) -> Dict:
    """批量生成VoxCPM音频（逐条串行转发独立子服务）

    Args:
        cancel_check: 可选的取消检查回调，返回 True 表示任务已被超时/取消，
                      应在每条之间调用以尽快跳出并释放 GPU。
    """
    from backend.services import get_speaker_by_id
    from backend.config import VOXCPM_HOST, VOXCPM_PORT

    audio_urls = []
    audio_files = []

    # 获取说话人信息（如果需要）
    ref_path = None
    speaker_ref_text = None
    speaker_name = None
    if mode in ["clone", "ultimate_clone"] and speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            ref_path = speaker.get("audio_path")
            speaker_ref_text = speaker.get("reference_text")
            speaker_name = speaker.get("name")

    VOXCPM_SERVICE_URL = f"http://{VOXCPM_HOST}:{VOXCPM_PORT}/tts"
    system_logger.info(f"【批量生成】VoxCPM 开始串行生成 | 数量: {count} | 模式: {mode}")

    timeout = aiohttp.ClientTimeout(total=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】VoxCPM 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                form_data = aiohttp.FormData()
                form_data.add_field('text', text)
                form_data.add_field('mode', mode)
                form_data.add_field('cfg_value', str(cfg_value))
                form_data.add_field('inference_timesteps', str(inference_timesteps))

                if ref_path:
                    form_data.add_field('reference_wav_path', ref_path)
                if speaker_ref_text:
                    form_data.add_field('prompt_text', speaker_ref_text)
                if control_prompt:
                    form_data.add_field('control_prompt', control_prompt)
                if voice_design_prompt:
                    form_data.add_field('voice_design_prompt', voice_design_prompt)

                async with session.post(VOXCPM_SERVICE_URL, data=form_data) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        system_logger.error(f"【批量生成】VoxCPM 第 {i+1}/{count} 个失败(HTTP {response.status}): {error_text[:200]}")
                        continue
                    result = await response.json()
                    if not result.get("success"):
                        system_logger.error(f"【批量生成】VoxCPM 第 {i+1}/{count} 个失败: {result.get('detail')}")
                        continue

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    system_logger.error(f"【批量生成】VoxCPM 第 {i+1}/{count} 个音频文件不存在: {audio_path}")
                    continue

                # 使用有意义的文件名并复制到 outputs 目录
                filename = _generate_meaningful_filename(
                    "voxcpm", mode, text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                    instruct_prompt=(control_prompt or voice_design_prompt)
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                _written_path = dest_path

                # 内容校验：不达标则删文件并跳过该条，不中断整批
                if not await _verify_batch_audio_async(dest_path, text, "VoxCPM", i, count):
                    _written_path = None
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】VoxCPM 第 {i+1}/{count} 个完成")

            except Exception as e:
                system_logger.error(f"【批量生成】VoxCPM 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _batch_generate_qwen3tts(text: str, mode: str, count: int,
                             speaker_id: str = None,
                             speaker: str = None,
                             voice_design_prompt: str = None,
                             progress_callback: Callable = None,
                             cancel_check: Callable[[], bool] = None) -> Dict:
    """批量生成Qwen3-TTS音频（逐条串行转发独立子服务）

    Args:
        cancel_check: 可选的取消检查回调，返回 True 表示任务已被超时/取消，
                      应在每条之间调用以尽快跳出并释放 GPU。
    """
    from backend.services import get_speaker_by_id
    from backend.config import QWEN3TTS_HOST, QWEN3TTS_PORT

    audio_urls = []
    audio_files = []

    # 获取说话人信息（如果需要）
    speaker_data = None
    speaker_name = None
    if mode == "voice_clone" and speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            speaker_data = speaker
            speaker_name = speaker.get("name")
        if not speaker_data:
            raise ValueError(f"说话人不存在: {speaker_id}")

    QWEN3TTS_SERVICE_URL = f"http://{QWEN3TTS_HOST}:{QWEN3TTS_PORT}/tts"
    system_logger.info(f"【批量生成】Qwen3-TTS 开始串行生成 | 数量: {count} | 模式: {mode}")

    timeout = aiohttp.ClientTimeout(total=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】Qwen3-TTS 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                form_data = aiohttp.FormData()
                form_data.add_field('text', text)
                form_data.add_field('mode', mode)

                if mode == "voice_clone" and speaker_data:
                    form_data.add_field('ref_audio_path', speaker_data.get("audio_path"))
                    _ref_text = speaker_data.get("reference_text", "")
                    if _ref_text:
                        form_data.add_field('ref_text', _ref_text)
                elif mode == "custom_voice":
                    # custom_voice 的预设音色名在前端字段 speaker 里（与单条路径一致），
                    # speaker_id 只是兜底别名
                    form_data.add_field('speaker', speaker or speaker_id or "vivian")
                if voice_design_prompt:
                    form_data.add_field('voice_design_prompt', voice_design_prompt)

                async with session.post(QWEN3TTS_SERVICE_URL, data=form_data) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        system_logger.error(f"【批量生成】Qwen3-TTS 第 {i+1}/{count} 个失败(HTTP {response.status}): {error_text[:200]}")
                        continue
                    result = await response.json()
                    if not result.get("success"):
                        system_logger.error(f"【批量生成】Qwen3-TTS 第 {i+1}/{count} 个失败: {result.get('detail')}")
                        continue

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    system_logger.error(f"【批量生成】Qwen3-TTS 第 {i+1}/{count} 个音频文件不存在: {audio_path}")
                    continue

                # 使用有意义的文件名并复制到 outputs 目录
                filename = _generate_meaningful_filename(
                    "qwen3tts", mode, text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                    instruct_prompt=voice_design_prompt
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                _written_path = dest_path

                # 内容校验：不达标则删文件并跳过该条，不中断整批
                if not await _verify_batch_audio_async(dest_path, text, "Qwen3-TTS", i, count):
                    _written_path = None
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】Qwen3-TTS 第 {i+1}/{count} 个完成")

            except Exception as e:
                system_logger.error(f"【批量生成】Qwen3-TTS 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _generate_single_omnivoice(
    session: aiohttp.ClientSession,
    text: str,
    mode: str,
    index: int,
    ref_path: str = None,
    speaker_ref_text: str = None,
    voice_design_prompt: str = None,
    omnivoice_url: str = "",
    speed: float = 1.0,
    num_steps: int = 25,
    count: int = 1
) -> Dict:
    """单个OmniVoice生成任务（受信号量控制）"""
    import soundfile as sf
    import time as _time

    _t_enter = _time.time()
    async with omnivoice_semaphore:  # 限制并发数
        _t_after_sem = _time.time()
        _sem_wait = _t_after_sem - _t_enter  # 等待信号量的耗时（并发被卡时会长）
        try:
            # 构建请求数据
            data = {
                "text": text,
                "mode": mode,
                "num_steps": num_steps,
                "speed": speed
            }
            if mode == "voice_clone" and ref_path:
                data["ref_audio"] = ref_path
                if speaker_ref_text:
                    data["ref_text"] = speaker_ref_text
            elif mode == "voice_design" and voice_design_prompt:
                data["voice_design_prompt"] = voice_design_prompt

            # 异步HTTP请求（超时120秒）
            timeout = aiohttp.ClientTimeout(total=120)
            _t_http_start = _time.time()
            async with session.post(omnivoice_url, data=data, timeout=timeout) as response:
                _t_http_end = _time.time()
                _http_dur = _t_http_end - _t_http_start  # 子服务处理单条的耗时
                if response.status != 200:
                    error_text = await response.text()
                    system_logger.error(
                        f"【批量生成】OmniVoice 第 {index+1}/{count} 个失败(HTTP {response.status}) "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s: {error_text}"
                    )
                    return {"success": False, "index": index}

                result = await response.json()
                if not result.get("success"):
                    system_logger.error(
                        f"【批量生成】OmniVoice 第 {index+1}/{count} 个合成失败 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                temp_audio_path = result.get("audio_path")
                if not temp_audio_path or not os.path.exists(temp_audio_path):
                    system_logger.error(
                        f"【批量生成】OmniVoice 第 {index+1}/{count} 个音频文件未生成 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                # 保存音频到 outputs 目录（统一命名：指令前置、时间戳压缩到末尾）
                _filename = _generate_meaningful_filename(
                    "omnivoice", mode, text, index=index, batch_total=count,
                    instruct_prompt=voice_design_prompt
                )
                output_path = os.path.join(OUTPUTS_DIR, _filename)
                audio_data, sample_rate = sf.read(temp_audio_path)
                sf.write(output_path, audio_data, samplerate=sample_rate)

                # 清理临时文件
                try:
                    os.remove(temp_audio_path)
                except Exception:
                    pass

                # 内容校验（需求2）：不达标则删文件并剔除该条，不中断整批
                if not await _verify_batch_audio_async(output_path, text, "OmniVoice", index, count):
                    return {"success": False, "index": index, "error": "verify_failed"}

                _total = _time.time() - _t_enter
                system_logger.info(
                    f"【批量生成】OmniVoice 第 {index+1}/{count} 个完成 "
                    f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s)"
                )
                return {
                    "success": True,
                    "index": index,
                    "audio_url": f"/audio/{os.path.basename(output_path)}",
                    "audio_file": os.path.basename(output_path)
                }

        except asyncio.TimeoutError:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】OmniVoice 第 {index+1}/{count} 个超时 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s)"
            )
            return {"success": False, "index": index, "error": "timeout"}
        except Exception as e:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】OmniVoice 第 {index+1}/{count} 个失败 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s): {type(e).__name__}: {e}"
            )
            return {"success": False, "index": index, "error": str(e)}


def _fix_voice_design_format(prompt: str) -> str:
    """
    修正声音设计属性的格式
    
    问题：用户可能输入 "宁夏话女，中年，高音调" 或 "女，老年甘肃话"（缺少逗号）
    修正："宁夏话，女，中年，高音调" 或 "女，老年，甘肃话"
    """
    import re
    if not prompt:
        return prompt
    
    dialects = ['四川话', '东北话', '河南话', '陕西话', '云南话', '贵州话', '桂林话',
                '甘肃话', '宁夏话', '济南话', '青岛话', '石家庄话']
    genders = ['男', '女']
    ages = ['儿童', '少年', '青年', '中年', '老年']
    pitches = ['极低音调', '低音调', '中音调', '高音调', '极高音调', '耳语']
    
    result = prompt
    
    # 迭代处理直到没有变化（处理多重粘连）
    max_iterations = 10
    for _ in range(max_iterations):
        prev_result = result
        
        # 1. 处理方言和性别之间缺少分隔符
        for dialect in dialects:
            for gender in genders:
                result = re.sub(f'{dialect}{gender}(?![\u4e00-\u9fff])', f'{dialect}，{gender}', result)
        
        # 2. 处理性别和年龄之间缺少分隔符
        for gender in genders:
            for age in ages:
                result = re.sub(f'{gender}{age}(?![\u4e00-\u9fff])', f'{gender}，{age}', result)
        
        # 3. 处理年龄和方言之间缺少分隔符
        for age in ages:
            for dialect in dialects:
                result = re.sub(f'{age}{dialect}(?![\u4e00-\u9fff])', f'{age}，{dialect}', result)
        
        # 4. 处理年龄和音调之间缺少分隔符
        for age in ages:
            for pitch in pitches:
                result = re.sub(f'{age}{pitch}(?![\u4e00-\u9fff])', f'{age}，{pitch}', result)
        
        # 5. 处理性别和音调之间缺少分隔符
        for gender in genders:
            for pitch in pitches:
                result = re.sub(f'{gender}{pitch}(?![\u4e00-\u9fff])', f'{gender}，{pitch}', result)
        
        # 6. 处理方言和音调之间缺少分隔符
        for dialect in dialects:
            for pitch in pitches:
                result = re.sub(f'{dialect}{pitch}(?![\u4e00-\u9fff])', f'{dialect}，{pitch}', result)
        
        if result == prev_result:
            break
    
    # 规范化分隔符
    result = result.replace(',', '，')
    result = re.sub(r'\s*，\s*', '，', result)
    result = re.sub(r'，+', '，', result)
    result = re.sub(r'^，|，$', '', result)
    
    return result.strip()


async def _batch_generate_omnivoice(text: str, mode: str, count: int,
                                    speaker_id: str = None,
                                    voice_design_prompt: str = None,
                                    num_steps: int = 25,
                                    speed: float = 1.0,
                                    progress_callback: Callable = None) -> Dict:
    """
    批量生成OmniVoice音频（并行版本）
    
    使用异步并行生成，并发数由 OMNIVOICE_CONCURRENCY 控制（默认2）
    注意：由于OmniVoice是独立HTTP服务，并行请求受服务端处理能力限制
    """
    from backend.services import get_speaker_by_id
    from backend.config import OMNIVOICE_HOST, OMNIVOICE_PORT
    
    audio_urls = []
    audio_files = []
    
    OMNIVOICE_SERVICE_URL = f"http://{OMNIVOICE_HOST}:{OMNIVOICE_PORT}/tts"
    
    # 修正声音设计格式
    if voice_design_prompt:
        voice_design_prompt = _fix_voice_design_format(voice_design_prompt)
    
    # 获取说话人信息（如果需要）
    ref_path = None
    speaker_ref_text = None
    if mode == "voice_clone" and speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            ref_path = speaker.get("audio_path")
            speaker_ref_text = speaker.get("reference_text")
    
    system_logger.info(f"【批量生成】OmniVoice 开始并行生成 | 数量: {count} | 并发度: {OMNIVOICE_CONCURRENCY}")
    import time as _time
    _batch_start = _time.time()
    
    # 报告初始进度
    if progress_callback:
        progress_callback(0, count)
    
    # 创建异步HTTP会话
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        # 创建所有任务
        pending_tasks = []
        for i in range(count):
            task = _generate_single_omnivoice(
                session=session,
                text=text,
                mode=mode,
                index=i,
                ref_path=ref_path,
                speaker_ref_text=speaker_ref_text,
                voice_design_prompt=voice_design_prompt,
                omnivoice_url=OMNIVOICE_SERVICE_URL,
                speed=speed,
                num_steps=num_steps,
                count=count
            )
            pending_tasks.append(task)
        
        # 使用 as_completed 来实时获取结果并更新进度
        completed = 0
        for coro in asyncio.as_completed(pending_tasks):
            try:
                result = await coro
                if result.get("success"):
                    audio_urls.append(result["audio_url"])
                    audio_files.append(result["audio_file"])
                completed += 1
                # 报告进度
                if progress_callback:
                    progress_callback(completed, count)
            except Exception as e:
                system_logger.error(f"【批量生成】OmniVoice 任务异常: {e}")
                completed += 1
                if progress_callback:
                    progress_callback(completed, count)
    
    success_count = len(audio_urls)
    _batch_dur = _time.time() - _batch_start
    _avg = (_batch_dur / count) if count else 0.0
    system_logger.info(
        f"【批量生成】OmniVoice 完成 | 成功: {success_count}/{count} 总耗时={_batch_dur:.1f}s "
        f"平均={_avg:.1f}s/条 并发度={OMNIVOICE_CONCURRENCY}"
    )
    
    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)
    
    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _batch_generate_cosyvoice(text: str, mode: str, count: int,
                                    speaker_id: str = None,
                                    control_prompt: str = None,
                                    progress_callback: Callable = None,
                                    speed: float = 1.0) -> Dict:
    """
    批量生成CosyVoice音频（并行版本）
    
    使用异步并行生成，并发数由 COSYVOICE_CONCURRENCY 控制（默认2）
    注意：由于CosyVoice是独立HTTP服务，并行请求受服务端处理能力限制
    """
    from backend.services import get_speaker_by_id
    from backend.config import COSYVOICE_HOST, COSYVOICE_PORT
    
    audio_urls = []
    audio_files = []
    completed_count = 0
    
    # 检查文本长度，CosyVoice 需要至少3个字符
    if len(text.strip()) < 3:
        raise ValueError(f"CosyVoice 需要至少3个字符的文本，当前只有 {len(text.strip())} 个字符")
    
    COSYVOICE_SERVICE_URL = f"http://{COSYVOICE_HOST}:{COSYVOICE_PORT}/tts"
    
    # 获取说话人信息（如果需要）
    ref_path = None
    prompt_text = None
    if speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            ref_path = speaker.get("audio_path")
            prompt_text = speaker.get("reference_text")
    
    system_logger.info(f"【批量生成】CosyVoice 开始并行生成 | 数量: {count} | 并发度: {COSYVOICE_CONCURRENCY} | 模式: {mode}")
    import time as _time
    _batch_start = _time.time()

    # 报告初始进度
    if progress_callback:
        progress_callback(0, count)
    
    # 创建异步HTTP会话
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        # 创建所有任务
        pending_tasks = []
        for i in range(count):
            task = _generate_single_cosyvoice(
                session=session,
                text=text,
                mode=mode,
                index=i,
                ref_path=ref_path,
                prompt_text=prompt_text,
                instruct_text=control_prompt,
                cosyvoice_url=COSYVOICE_SERVICE_URL,
                count=count,
                speed=speed
            )
            pending_tasks.append(task)
        
        # 使用 as_completed 来实时获取结果并更新进度
        completed = 0
        for coro in asyncio.as_completed(pending_tasks):
            try:
                result = await coro
                if result.get("success"):
                    audio_urls.append(result["audio_url"])
                    audio_files.append(result["audio_file"])
                completed += 1
                # 报告进度
                if progress_callback:
                    progress_callback(completed, count)
            except Exception as e:
                system_logger.error(f"【批量生成】CosyVoice 任务异常: {e}")
                completed += 1
                if progress_callback:
                    progress_callback(completed, count)
    
    success_count = len(audio_urls)
    _batch_dur = _time.time() - _batch_start
    _avg = (_batch_dur / count) if count else 0.0
    system_logger.info(
        f"【批量生成】CosyVoice 完成 | 成功: {success_count}/{count} 总耗时={_batch_dur:.1f}s "
        f"平均={_avg:.1f}s/条 并发度={COSYVOICE_CONCURRENCY}"
    )

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _generate_single_cosyvoice(
    session: aiohttp.ClientSession,
    text: str,
    mode: str,
    index: int,
    ref_path: str = None,
    prompt_text: str = None,
    instruct_text: str = None,
    cosyvoice_url: str = "",
    count: int = 1,
    speed: float = 1.0
) -> Dict:
    """单个CosyVoice生成任务（受信号量控制）"""
    import soundfile as sf
    import time as _time

    _t_enter = _time.time()
    async with cosyvoice_semaphore:  # 限制并发数
        _t_after_sem = _time.time()
        _sem_wait = _t_after_sem - _t_enter  # 等待信号量的耗时（并发被卡时会长）
        try:
            # 构建请求数据
            data = {
                "text": text,
                "mode": mode,
                "output_format": "url",
                "speed": speed
            }

            if mode == "zero_shot":
                if ref_path:
                    data["prompt_wav_path"] = ref_path
                if prompt_text:
                    data["prompt_text"] = prompt_text
            elif mode == "instruct":
                if ref_path:
                    data["prompt_wav_path"] = ref_path
                if instruct_text is not None:
                    data["instruct_text"] = instruct_text
            elif mode == "cross_lingual":
                if ref_path:
                    data["prompt_wav_path"] = ref_path

            # 异步HTTP请求（超时120秒）
            timeout = aiohttp.ClientTimeout(total=120)
            _t_http_start = _time.time()
            async with session.post(cosyvoice_url, data=data, timeout=timeout) as response:
                _t_http_end = _time.time()
                _http_dur = _t_http_end - _t_http_start  # 子服务处理单条的耗时
                if response.status != 200:
                    error_text = await response.text()
                    system_logger.error(
                        f"【批量生成】CosyVoice 第 {index+1}/{count} 个失败(HTTP {response.status}) "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s: {error_text}"
                    )
                    return {"success": False, "index": index}

                result = await response.json()
                if not result.get("success"):
                    system_logger.error(
                        f"【批量生成】CosyVoice 第 {index+1}/{count} 个合成失败 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                temp_audio_path = result.get("audio_path")
                if not temp_audio_path or not os.path.exists(temp_audio_path):
                    system_logger.error(
                        f"【批量生成】CosyVoice 第 {index+1}/{count} 个音频文件未生成 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                # 保存音频到 outputs 目录（统一命名：指令前置、时间戳压缩到末尾）
                _filename = _generate_meaningful_filename(
                    "cosyvoice", mode, text, index=index, batch_total=count,
                    instruct_prompt=instruct_text
                )
                output_path = os.path.join(OUTPUTS_DIR, _filename)
                audio_data, sample_rate = sf.read(temp_audio_path)
                sf.write(output_path, audio_data, samplerate=sample_rate)

                # 清理临时文件
                try:
                    os.remove(temp_audio_path)
                except Exception:
                    pass

                # 内容校验（需求2）：不达标则删文件并剔除该条，不中断整批
                # instruct 模式（含方言指令）发音由指令控制，普通话 ASR 无法正确识别，
                # 用更宽松的阈值，仅拦截明显生成错误，避免方言语音被误杀。
                from backend.config import AUDIO_VERIFY_INSTRUCT_THRESHOLD
                _verify_thresh = AUDIO_VERIFY_INSTRUCT_THRESHOLD if mode == "instruct" else None
                if not await _verify_batch_audio_async(
                        output_path, text, "CosyVoice", index, count, threshold=_verify_thresh):
                    return {"success": False, "index": index, "error": "verify_failed"}

                _total = _time.time() - _t_enter
                system_logger.info(
                    f"【批量生成】CosyVoice 第 {index+1}/{count} 个完成 "
                    f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s)"
                )
                return {
                    "success": True,
                    "index": index,
                    "audio_url": f"/audio/{os.path.basename(output_path)}",
                    "audio_file": os.path.basename(output_path)
                }

        except asyncio.TimeoutError:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】CosyVoice 第 {index+1}/{count} 个超时 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s)"
            )
            return {"success": False, "index": index, "error": "timeout"}
        except Exception as e:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】CosyVoice 第 {index+1}/{count} 个失败 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s): {type(e).__name__}: {e}"
            )
            return {"success": False, "index": index, "error": str(e)}


async def _batch_generate_pilottts(text: str, mode: str, count: int,
                                    speaker_id: str = None,
                                    emotion: str = None,
                                    language: str = "zh",
                                    progress_callback: Callable = None) -> Dict:
    """
    批量生成PilotTTS音频（并行版本）

    使用异步并行生成，并发数由 GPU_MODEL_CONCURRENCY 控制（默认1，串行）
    PilotTTS 是独立 GPU 服务，串行执行避免显存冲突
    """
    from backend.services import get_speaker_by_id
    from backend.config import PILOTTS_HOST, PILOTTS_PORT

    audio_urls = []
    audio_files = []

    PILOTTS_SERVICE_URL = f"http://{PILOTTS_HOST}:{PILOTTS_PORT}/tts"

    # 获取说话人信息
    ref_path = None
    if speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            ref_path = speaker.get("audio_path")

    system_logger.info(f"【批量生成】PilotTTS 开始并行生成 | 数量: {count} | 模式: {mode} | 并发度: {GPU_MODEL_CONCURRENCY}")
    import time as _time
    _batch_start = _time.time()

    # 报告初始进度
    if progress_callback:
        progress_callback(0, count)

    # 创建异步HTTP会话
    timeout = aiohttp.ClientTimeout(total=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        # 创建所有任务
        pending_tasks = []
        for i in range(count):
            task = _generate_single_pilottts(
                session=session,
                text=text,
                mode=mode,
                index=i,
                ref_path=ref_path,
                emotion=emotion,
                language=language,
                pilottts_url=PILOTTS_SERVICE_URL,
                count=count
            )
            pending_tasks.append(task)

        # 使用 as_completed 来实时获取结果并更新进度
        completed = 0
        for coro in asyncio.as_completed(pending_tasks):
            try:
                result = await coro
                if result.get("success"):
                    audio_urls.append(result["audio_url"])
                    audio_files.append(result["audio_file"])
                completed += 1
                if progress_callback:
                    progress_callback(completed, count)
            except Exception as e:
                system_logger.error(f"【批量生成】PilotTTS 任务异常: {e}")
                completed += 1
                if progress_callback:
                    progress_callback(completed, count)

    success_count = len(audio_urls)
    _batch_dur = _time.time() - _batch_start
    _avg = (_batch_dur / count) if count else 0.0
    system_logger.info(
        f"【批量生成】PilotTTS 完成 | 成功: {success_count}/{count} 总耗时={_batch_dur:.1f}s "
        f"平均={_avg:.1f}s/条 并发度={GPU_MODEL_CONCURRENCY}"
    )

    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _generate_single_pilottts(
    session: aiohttp.ClientSession,
    text: str,
    mode: str,
    index: int,
    ref_path: str = None,
    emotion: str = None,
    language: str = "zh",
    pilottts_url: str = "",
    count: int = 1
) -> Dict:
    """单个PilotTTS生成任务（受信号量控制）"""
    import soundfile as sf
    import time as _time

    _t_enter = _time.time()
    async with pilottts_semaphore:  # 限制并发数
        _t_after_sem = _time.time()
        _sem_wait = _t_after_sem - _t_enter  # 等待信号量的耗时（并发被卡时会长）
        try:
            # 构建请求数据
            data = {
                "text": text,
                "mode": mode,
                "ref_path": ref_path or "",
                "language": language,
            }
            if mode == "emotion" and emotion:
                data["emotion"] = emotion

            # 异步HTTP请求（超时300秒，PilotTTS生成较慢）
            timeout = aiohttp.ClientTimeout(total=300)
            _t_http_start = _time.time()
            async with session.post(pilottts_url, data=data, timeout=timeout) as response:
                _t_http_end = _time.time()
                _http_dur = _t_http_end - _t_http_start  # 子服务处理单条的耗时
                if response.status != 200:
                    error_text = await response.text()
                    system_logger.error(
                        f"【批量生成】PilotTTS 第 {index+1}/{count} 个失败(HTTP {response.status}) "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s: {error_text}"
                    )
                    return {"success": False, "index": index}

                result = await response.json()
                if not result.get("success"):
                    system_logger.error(
                        f"【批量生成】PilotTTS 第 {index+1}/{count} 个合成失败 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                temp_audio_path = result.get("audio_path")
                if not temp_audio_path or not os.path.exists(temp_audio_path):
                    system_logger.error(
                        f"【批量生成】PilotTTS 第 {index+1}/{count} 个音频文件未生成 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                # 保存音频到 outputs 目录（统一命名：指令前置、时间戳压缩到末尾）
                _filename = _generate_meaningful_filename(
                    "pilottts", mode, text, index=index, batch_total=count,
                    instruct_prompt=emotion
                )
                output_path = os.path.join(OUTPUTS_DIR, _filename)
                audio_data, sample_rate = sf.read(temp_audio_path)
                sf.write(output_path, audio_data, samplerate=sample_rate)

                # 清理临时文件
                try:
                    os.remove(temp_audio_path)
                except Exception:
                    pass

                # 内容校验（需求2）：不达标则删文件并剔除该条，不中断整批
                if not await _verify_batch_audio_async(output_path, text, "PilotTTS", index, count):
                    return {"success": False, "index": index, "error": "verify_failed"}

                _total = _time.time() - _t_enter
                system_logger.info(
                    f"【批量生成】PilotTTS 第 {index+1}/{count} 个完成 "
                    f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s)"
                )
                return {
                    "success": True,
                    "index": index,
                    "audio_url": f"/audio/{os.path.basename(output_path)}",
                    "audio_file": os.path.basename(output_path)
                }

        except asyncio.TimeoutError:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】PilotTTS 第 {index+1}/{count} 个超时 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s)"
            )
            return {"success": False, "index": index, "error": "timeout"}
        except Exception as e:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】PilotTTS 第 {index+1}/{count} 个失败 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s): {type(e).__name__}: {e}"
            )
            return {"success": False, "index": index, "error": str(e)}




@router.post("/download-zip")
async def batch_download_zip(request: Request, zip_name: str = Form(None)):
    """
    批量下载 - 将多个音频文件打包成ZIP
    
    参数:
    - files: 音频文件名列表（不包含路径）
    - zip_name: ZIP包名称（可选）
    """
    try:
        # 从表单数据中获取文件列表
        form_data = await request.form()
        files = []
        for key in form_data.keys():
            if key == 'files':
                value = form_data.getlist(key)
                if value:
                    files.extend(value)
        
        if not files:
            raise HTTPException(status_code=400, detail="文件列表不能为空")
        
        if len(files) > 100:
            raise HTTPException(status_code=400, detail="单次下载文件数量不能超过100个")
        
        # 生成ZIP包名称
        if not zip_name:
            zip_name = f"batch_download_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        if not zip_name.endswith('.zip'):
            zip_name += '.zip'
        
        # 创建ZIP包（内存中）
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
            for filename in files:
                file_path = os.path.join(OUTPUTS_DIR, filename)
                if os.path.exists(file_path):
                    zf.write(file_path, filename)
                else:
                    system_logger.warning(f"【批量下载】文件不存在: {file_path}")
        
        zip_buffer.seek(0)
        
        system_logger.info(f"【批量下载】创建ZIP包: {zip_name}, 包含 {len(files)} 个文件")
        
        return StreamingResponse(
            zip_buffer,
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename={zip_name}"}
        )
        
    except HTTPException:
        raise
    except Exception as e:
        system_logger.error(f"【批量下载】错误: {e}")
        raise HTTPException(status_code=500, detail=f"创建ZIP包失败: {str(e)}")


@router.get("/config")
async def get_batch_config():
    """
    获取批量生成配置和系统状态
    
    返回:
    - 各模型的并发配置
    - 当前GPU显存状态（如果可用）
    - 建议的最大并发数
    """
    try:
        import torch
        
        config = {
            "concurrency": {
                "omnivoice": OMNIVOICE_CONCURRENCY,
                "voxcpm": GPU_MODEL_CONCURRENCY,
                "qwen3tts": GPU_MODEL_CONCURRENCY,
                "gptsovits": GPTSOVITS_CONCURRENCY,
                "note": "本地GPU模型保持顺序执行以避免爆显存"
            },
            "gpu_info": {}
        }
        
        # 获取GPU信息
        if torch.cuda.is_available():
            gpu_count = torch.cuda.device_count()
            config["gpu_info"]["device_count"] = gpu_count
            config["gpu_info"]["devices"] = []
            
            for i in range(gpu_count):
                props = torch.cuda.get_device_properties(i)
                total_memory = props.total_memory / (1024**3)  # GB
                allocated = torch.cuda.memory_allocated(i) / (1024**3)  # GB
                reserved = torch.cuda.memory_reserved(i) / (1024**3)  # GB
                free = total_memory - allocated
                
                config["gpu_info"]["devices"].append({
                    "id": i,
                    "name": props.name,
                    "total_memory_gb": round(total_memory, 2),
                    "allocated_memory_gb": round(allocated, 2),
                    "reserved_memory_gb": round(reserved, 2),
                    "free_memory_gb": round(free, 2),
                    "utilization_percent": round((allocated / total_memory) * 100, 1)
                })
            
            # 根据显存使用情况给出建议
            primary_gpu = config["gpu_info"]["devices"][0]
            if primary_gpu["free_memory_gb"] < 4:
                config["recommendation"] = "显存紧张，建议降低批量生成数量或减少并发"
            elif primary_gpu["free_memory_gb"] < 8:
                config["recommendation"] = "显存充足，可以使用默认配置"
            else:
                config["recommendation"] = "显存非常充足，可以考虑增加OmniVoice并发数"
        else:
            config["gpu_info"]["available"] = False
            config["recommendation"] = "未检测到GPU，仅CPU模式可用"
        
        return {
            "success": True,
            "config": config
        }
        
    except Exception as e:
        system_logger.error(f"【批量配置】获取配置失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取配置失败: {str(e)}")


# ========== GPT-SoVITS 批量生成 ==========

async def _batch_generate_gptsovits(text: str, mode: str, count: int,
                                     speaker_id: str = None,
                                     version: str = "v2",
                                     progress_callback: Callable = None,
                                     gen_params: dict = None) -> Dict:
    """
    批量生成 GPT-SoVITS 音频（串行版本）

    GPT-SoVITS 是独立 GPU 服务，串行执行避免爆显存
    """
    from backend.services import get_speaker_by_id
    from backend.config import GPTSOVITS_HOST, GPTSOVITS_PORT

    audio_urls = []
    audio_files = []

    GPTSOVITS_SERVICE_URL = f"http://{GPTSOVITS_HOST}:{GPTSOVITS_PORT}/tts"

    # 获取说话人信息
    ref_path = None
    prompt_text = None
    speaker_name = None
    if speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            ref_path = speaker.get("audio_path")
            prompt_text = speaker.get("reference_text")
            speaker_name = speaker.get("name")

    if not ref_path or not prompt_text:
        raise ValueError("GPT-SoVITS 需要参考音频和参考文本，请选择有参考文本的说话人")

    system_logger.info(f"【批量生成】GPT-SoVITS 开始串行生成 | 数量: {count} | 版本: {version} | 并发度: {GPTSOVITS_CONCURRENCY}")
    import time as _time
    _batch_start = _time.time()

    if progress_callback:
        progress_callback(0, count)

    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        pending_tasks = []
        for i in range(count):
            task = _generate_single_gptsovits(
                session=session,
                text=text,
                mode=mode,
                index=i,
                ref_path=ref_path,
                prompt_text=prompt_text,
                version=version,
                gptsovits_url=GPTSOVITS_SERVICE_URL,
                count=count,
                gen_params=gen_params
            )
            pending_tasks.append(task)

        completed = 0
        for coro in asyncio.as_completed(pending_tasks):
            try:
                result = await coro
                if result.get("success"):
                    audio_urls.append(result["audio_url"])
                    audio_files.append(result["audio_file"])
                completed += 1
                if progress_callback:
                    progress_callback(completed, count)
            except Exception as e:
                system_logger.error(f"【批量生成】GPT-SoVITS 任务异常: {e}")
                completed += 1
                if progress_callback:
                    progress_callback(completed, count)

    success_count = len(audio_urls)
    _batch_dur = _time.time() - _batch_start
    _avg = (_batch_dur / count) if count else 0.0
    system_logger.info(
        f"【批量生成】GPT-SoVITS 完成 | 成功: {success_count}/{count} 总耗时={_batch_dur:.1f}s "
        f"平均={_avg:.1f}s/条 并发度={GPTSOVITS_CONCURRENCY}"
    )

    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _generate_single_gptsovits(
    session: aiohttp.ClientSession,
    text: str,
    mode: str,
    index: int,
    ref_path: str = None,
    prompt_text: str = None,
    version: str = "v2",
    gptsovits_url: str = "",
    count: int = 1,
    gen_params: dict = None
) -> Dict:
    """单个 GPT-SoVITS 生成任务（受信号量控制）"""
    import soundfile as sf
    import time as _time

    _t_enter = _time.time()
    async with gptsovits_semaphore:  # 限制并发数
        _t_after_sem = _time.time()
        _sem_wait = _t_after_sem - _t_enter  # 等待信号量的耗时（并发被卡时会长）
        try:
            _gp = gen_params or {}
            data = {
                "text": text,
                "text_lang": "zh",
                "prompt_text": prompt_text,
                "prompt_lang": "zh",
                "ref_audio_path": ref_path,
                "version": version,
                "output_format": "url",
                # 透传进阶采样参数（speed → speed_factor）
                "speed_factor": _gp.get('speed', 1.0),
                "top_k": _gp.get('top_k', 15),
                "top_p": _gp.get('top_p', 1.0),
                "temperature": _gp.get('temperature', 1.0),
                "text_split_method": _gp.get('text_split_method', 'cut5'),
            }
            # V5 采样参数（可选）：不传时子服务按版本取默认（v5turbo=4步/cfg0，v5dev=32步/cfg1.30）
            if _gp.get('sample_steps') is not None:
                data["sample_steps"] = _gp.get('sample_steps')
            if _gp.get('cfg_rate') is not None:
                data["cfg_rate"] = _gp.get('cfg_rate')

            # 异步HTTP请求（超时120秒）
            timeout = aiohttp.ClientTimeout(total=120)
            _t_http_start = _time.time()
            async with session.post(gptsovits_url, data=data, timeout=timeout) as response:
                _t_http_end = _time.time()
                _http_dur = _t_http_end - _t_http_start  # 子服务处理单条的耗时
                if response.status != 200:
                    error_text = await response.text()
                    system_logger.error(
                        f"【批量生成】GPT-SoVITS 第 {index+1}/{count} 个失败(HTTP {response.status}) "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s: {error_text}"
                    )
                    return {"success": False, "index": index}

                result = await response.json()
                if not result.get("success"):
                    system_logger.error(
                        f"【批量生成】GPT-SoVITS 第 {index+1}/{count} 个合成失败 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                temp_audio_path = result.get("audio_path")
                if not temp_audio_path or not os.path.exists(temp_audio_path):
                    system_logger.error(
                        f"【批量生成】GPT-SoVITS 第 {index+1}/{count} 个音频文件未生成 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                # 保存音频到 outputs 目录（统一命名：版本前缀、时间戳压缩到末尾）
                _filename = _generate_meaningful_filename(
                    "gptsovits", mode, text, index=index, batch_total=count,
                    prefix=version
                )
                output_path = os.path.join(OUTPUTS_DIR, _filename)
                audio_data, sample_rate = sf.read(temp_audio_path)
                sf.write(output_path, audio_data, samplerate=sample_rate)

                # 清理临时文件
                try:
                    os.remove(temp_audio_path)
                except Exception:
                    pass

                # 内容校验（需求2）：不达标则删文件并剔除该条，不中断整批
                if not await _verify_batch_audio_async(output_path, text, "GPT-SoVITS", index, count):
                    return {"success": False, "index": index, "error": "verify_failed"}

                _total = _time.time() - _t_enter
                system_logger.info(
                    f"【批量生成】GPT-SoVITS 第 {index+1}/{count} 个完成 "
                    f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s)"
                )
                return {
                    "success": True,
                    "index": index,
                    "audio_url": f"/audio/{os.path.basename(output_path)}",
                    "audio_file": os.path.basename(output_path)
                }

        except asyncio.TimeoutError:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】GPT-SoVITS 第 {index+1}/{count} 个超时 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s)"
            )
            return {"success": False, "index": index, "error": "timeout"}
        except Exception as e:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】GPT-SoVITS 第 {index+1}/{count} 个失败 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s): {type(e).__name__}: {e}"
            )
            return {"success": False, "index": index, "error": str(e)}


async def _batch_generate_dotstts(text: str, mode: str, count: int,
                             speaker_id: str = None,
                             num_steps: int = 16,
                             guidance_scale: float = 1.2,
                             speaker_scale: float = 1.5,
                             language: str = None,
                             progress_callback: Callable = None,
                             cancel_check: Callable[[], bool] = None,
                             instruct_prompt: str = None) -> Dict:
    """批量生成dots.tts音频（逐条串行转发独立子服务）

    Args:
        cancel_check: 可选的取消检查回调，返回 True 表示任务已被超时/取消，
                      应在每条之间调用以尽快跳出并释放 GPU。
        instruct_prompt: 指令文本（instruct 模式下拼入 text，由 instruction_tts
                         模板的 [带指令文本] 前缀承载）。
    """
    from backend.services import get_speaker_by_id
    from backend.config import DOTSTTS_HOST, DOTSTTS_PORT

    audio_urls = []
    audio_files = []

    # 获取说话人信息（如果需要）
    ref_path = None
    prompt_text = None
    speaker_name = None
    if speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            ref_path = speaker.get("audio_path")
            prompt_text = speaker.get("reference_text")
            speaker_name = speaker.get("name")

    DOTSTTS_SERVICE_URL = f"http://{DOTSTTS_HOST}:{DOTSTTS_PORT}/tts"
    system_logger.info(f"【批量生成】dots.tts 开始串行生成 | 数量: {count} | 模式: {mode}")

    timeout = aiohttp.ClientTimeout(total=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】dots.tts 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                form_data = aiohttp.FormData()
                form_data.add_field('text', text)
                form_data.add_field('mode', mode)
                form_data.add_field('num_steps', str(num_steps))
                form_data.add_field('guidance_scale', str(guidance_scale))
                form_data.add_field('speaker_scale', str(speaker_scale))

                if language:
                    form_data.add_field('language', language)
                if instruct_prompt:
                    form_data.add_field('instruct_prompt', instruct_prompt)

                if mode == "voice_clone" and ref_path:
                    form_data.add_field('prompt_audio_path', ref_path)
                    if prompt_text:
                        form_data.add_field('prompt_text', prompt_text)

                async with session.post(DOTSTTS_SERVICE_URL, data=form_data) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        system_logger.error(f"【批量生成】dots.tts 第 {i+1}/{count} 个失败(HTTP {response.status}): {error_text[:200]}")
                        continue
                    result = await response.json()
                    if not result.get("success"):
                        system_logger.error(f"【批量生成】dots.tts 第 {i+1}/{count} 个失败: {result.get('detail')}")
                        continue

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    system_logger.error(f"【批量生成】dots.tts 第 {i+1}/{count} 个音频文件不存在: {audio_path}")
                    continue

                # 使用有意义的文件名并复制到 outputs 目录
                filename = _generate_meaningful_filename(
                    "dotstts", mode, text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                    instruct_prompt=instruct_prompt
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                _written_path = dest_path

                # 内容校验：instruct 模式（含方言/风格化指令）用宽松阈值
                _verify_thresh = None
                if mode == "instruct":
                    from backend.config import AUDIO_VERIFY_INSTRUCT_THRESHOLD
                    _verify_thresh = AUDIO_VERIFY_INSTRUCT_THRESHOLD
                if not await _verify_batch_audio_async(dest_path, text, "dots.tts", i, count,
                                            threshold=_verify_thresh):
                    _written_path = None
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】dots.tts 第 {i+1}/{count} 个完成")

            except Exception as e:
                system_logger.error(f"【批量生成】dots.tts 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _batch_generate_fishspeech(text: str, mode: str, count: int,
                                      clone_speaker_id: str = None,
                                      reference_text: str = None,
                                      temperature: float = 0.8,
                                      top_p: float = 0.8,
                                      repetition_penalty: float = 1.1,
                                      progress_callback: Callable = None) -> Dict:
    """
    批量生成 Fish-Speech 音频（串行版本）

    Fish-Speech 是独立 GPU 服务，串行执行避免爆显存
    """
    from backend.services import get_speaker_by_id
    from backend.config import FISHSPEECH_HOST, FISHSPEECH_PORT

    audio_urls = []
    audio_files = []

    FISHSPEECH_SERVICE_URL = f"http://{FISHSPEECH_HOST}:{FISHSPEECH_PORT}/tts"

    # 获取说话人信息
    speaker_name = None
    if clone_speaker_id:
        speaker = get_speaker_by_id(clone_speaker_id)
        if speaker:
            speaker_name = speaker.get("name")
            if not reference_text:
                reference_text = speaker.get("reference_text")

    system_logger.info(f"【批量生成】Fish-Speech 开始串行生成 | 数量: {count} | 并发度: 1")
    import time as _time
    _batch_start = _time.time()

    if progress_callback:
        progress_callback(0, count)

    timeout = aiohttp.ClientTimeout(total=180)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        pending_tasks = []
        for i in range(count):
            task = _generate_single_fishspeech(
                session=session,
                text=text,
                mode=mode,
                index=i,
                clone_speaker_id=clone_speaker_id,
                reference_text=reference_text,
                temperature=temperature,
                top_p=top_p,
                repetition_penalty=repetition_penalty,
                fishspeech_url=FISHSPEECH_SERVICE_URL,
                count=count
            )
            pending_tasks.append(task)

        completed = 0
        for coro in asyncio.as_completed(pending_tasks):
            try:
                result = await coro
                if result.get("success"):
                    audio_urls.append(result["audio_url"])
                    audio_files.append(result["audio_file"])
                completed += 1
                if progress_callback:
                    progress_callback(completed, count)
            except Exception as e:
                system_logger.error(f"【批量生成】Fish-Speech 任务异常: {e}")
                completed += 1
                if progress_callback:
                    progress_callback(completed, count)

    success_count = len(audio_urls)
    _batch_dur = _time.time() - _batch_start
    _avg = (_batch_dur / count) if count else 0.0
    system_logger.info(
        f"【批量生成】Fish-Speech 完成 | 成功: {success_count}/{count} 总耗时={_batch_dur:.1f}s "
        f"平均={_avg:.1f}s/条 并发度=1"
    )

    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _generate_single_fishspeech(
    session: aiohttp.ClientSession,
    text: str,
    mode: str,
    index: int,
    clone_speaker_id: str = None,
    reference_text: str = None,
    temperature: float = 0.8,
    top_p: float = 0.8,
    repetition_penalty: float = 1.1,
    fishspeech_url: str = "",
    count: int = 1
) -> Dict:
    """单个 Fish-Speech 生成任务（受信号量控制）"""
    import soundfile as sf
    import time as _time

    _t_enter = _time.time()
    async with fishspeech_semaphore:  # 限制并发数
        _t_after_sem = _time.time()
        _sem_wait = _t_after_sem - _t_enter
        try:
            # 构建请求数据
            data = {
                "text": text,
                "mode": mode,
                "temperature": str(temperature),
                "top_p": str(top_p),
                "repetition_penalty": str(repetition_penalty),
            }
            if clone_speaker_id:
                data["clone_speaker_id"] = clone_speaker_id
            if reference_text:
                data["reference_text"] = reference_text

            # 异步HTTP请求（超时180秒）
            timeout = aiohttp.ClientTimeout(total=180)
            _t_http_start = _time.time()
            async with session.post(fishspeech_url, data=data, timeout=timeout) as response:
                _t_http_end = _time.time()
                _http_dur = _t_http_end - _t_http_start
                if response.status not in (200, 201):
                    error_text = await response.text()
                    system_logger.error(
                        f"【批量生成】Fish-Speech 第 {index+1}/{count} 个失败(HTTP {response.status}) "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s: {error_text}"
                    )
                    return {"success": False, "index": index}

                result = await response.json()

                temp_audio_path = result.get("audio_path")
                if not temp_audio_path or not os.path.exists(temp_audio_path):
                    system_logger.error(
                        f"【批量生成】Fish-Speech 第 {index+1}/{count} 个音频文件未生成 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                # 保存音频到 outputs 目录
                from backend.services import get_speaker_by_id
                _speaker_name = None
                if clone_speaker_id:
                    _speaker = get_speaker_by_id(clone_speaker_id)
                    if _speaker:
                        _speaker_name = _speaker.get("name")

                _filename = _generate_meaningful_filename(
                    "fishspeech", mode, text, index=index, batch_total=count,
                    speaker_name=_speaker_name
                )
                output_path = os.path.join(OUTPUTS_DIR, _filename)
                audio_data, sample_rate = sf.read(temp_audio_path)
                sf.write(output_path, audio_data, samplerate=sample_rate)

                # 清理临时文件
                try:
                    os.remove(temp_audio_path)
                except Exception:
                    pass

                # 内容校验
                if not await _verify_batch_audio_async(output_path, text, "Fish-Speech", index, count):
                    return {"success": False, "index": index, "error": "verify_failed"}

                _total = _time.time() - _t_enter
                system_logger.info(
                    f"【批量生成】Fish-Speech 第 {index+1}/{count} 个完成 "
                    f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s)"
                )
                return {
                    "success": True,
                    "index": index,
                    "audio_url": f"/audio/{os.path.basename(output_path)}",
                    "audio_file": os.path.basename(output_path)
                }

        except asyncio.TimeoutError:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】Fish-Speech 第 {index+1}/{count} 个超时 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s)"
            )
            return {"success": False, "index": index, "error": "timeout"}
        except Exception as e:
            _total = _time.time() - _t_enter
            system_logger.error(
                f"【批量生成】Fish-Speech 第 {index+1}/{count} 个失败 "
                f"总耗时={_total:.1f}s (信号量等待={_sem_wait:.1f}s): {type(e).__name__}: {e}"
            )
            return {"success": False, "index": index, "error": str(e)}


async def _batch_generate_indextts(text: str, mode: str, count: int,
                              speaker_id: str = None,
                              emotion_text: str = None,
                              progress_callback: Callable = None,
                              cancel_check: Callable[[], bool] = None,
                              temperature: float = 0.8,
                              top_p: float = 0.8,
                              top_k: int = 30,
                              emo_alpha: float = 0.6) -> Dict:
    """批量生成IndexTTS音频（逐条串行转发独立子服务）

    Args:
        cancel_check: 可选的取消检查回调，返回 True 表示任务已被超时/取消，
                      应在每条之间调用以尽快跳出并释放 GPU。
    """
    from backend.services import get_speaker_by_id
    from backend.config import INDEXTTS_HOST, INDEXTTS_PORT

    audio_urls = []
    audio_files = []

    # 获取说话人信息
    ref_path = None
    speaker_name = None
    if speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            ref_path = speaker.get("audio_path")
            speaker_name = speaker.get("name")

    if not ref_path:
        raise ValueError("IndexTTS需要提供参考音频（speaker_id）")

    INDEXTTS_SERVICE_URL = f"http://{INDEXTTS_HOST}:{INDEXTTS_PORT}/tts"
    system_logger.info(f"【批量生成】IndexTTS 开始串行生成 | 数量: {count}")

    timeout = aiohttp.ClientTimeout(total=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】IndexTTS 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                form_data = aiohttp.FormData()
                form_data.add_field('text', text)
                form_data.add_field('spk_audio_prompt', ref_path)
                form_data.add_field('temperature', str(temperature))
                form_data.add_field('top_p', str(top_p))
                form_data.add_field('top_k', str(top_k))
                if emotion_text and emotion_text.strip():
                    form_data.add_field('emotion_text', emotion_text)
                    form_data.add_field('emo_alpha', str(emo_alpha))

                async with session.post(INDEXTTS_SERVICE_URL, data=form_data) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        system_logger.error(f"【批量生成】IndexTTS 第 {i+1}/{count} 个失败(HTTP {response.status}): {error_text[:200]}")
                        continue
                    result = await response.json()
                    if not result.get("success"):
                        system_logger.error(f"【批量生成】IndexTTS 第 {i+1}/{count} 个失败: {result.get('detail')}")
                        continue

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    system_logger.error(f"【批量生成】IndexTTS 第 {i+1}/{count} 个音频文件不存在: {audio_path}")
                    continue

                # 使用有意义的文件名并复制到 outputs 目录
                filename = _generate_meaningful_filename(
                    "indextts", mode, text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                    instruct_prompt=emotion_text
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                _written_path = dest_path

                # 内容校验
                if not await _verify_batch_audio_async(dest_path, text, "IndexTTS", i, count):
                    _written_path = None
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】IndexTTS 第 {i+1}/{count} 个完成")

            except Exception as e:
                system_logger.error(f"【批量生成】IndexTTS 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _batch_generate_breeze(text: str, mode: str, count: int,
                                 speaker_id: str = None,
                                 voice_design_prompt: str = None,
                                 control_prompt: str = None,
                                 cfg_scale: float = None,
                                 progress_callback: Callable = None,
                                 cancel_check: Callable[[], bool] = None) -> Dict:
    """批量生成Breeze TTS音频（逐条串行转发独立子服务，仅随机改变 seed 抽卡）

    Args:
        cancel_check: 可选的取消检查回调，返回 True 表示任务已被超时/取消，
                      应在每条之间调用以尽快跳出并释放 GPU。
    """
    from backend.services import get_speaker_by_id
    from backend.config import BREEZE_HOST, BREEZE_PORT

    audio_urls = []
    audio_files = []

    # 克隆类模式解析参考音频；指令类模式确定 instruction
    ref_path = None
    ref_text = None
    speaker_name = None
    instruction = None
    if mode in ("voice_clone", "voice_direction"):
        if not speaker_id:
            raise ValueError(f"Breeze {mode} 模式需要 speaker_id")
        speaker = get_speaker_by_id(speaker_id)
        if not speaker:
            raise ValueError(f"说话人不存在: {speaker_id}")
        ref_path = speaker.get("audio_path")
        ref_text = speaker.get("reference_text", "")
        speaker_name = speaker.get("name")
        if not ref_path or not os.path.exists(ref_path):
            raise ValueError(f"参考音频不存在: {ref_path}")
        if not ref_text:
            raise ValueError(f"说话人 {speaker_name} 缺少参考文字稿（精确 transcript）")
        if mode == "voice_direction":
            instruction = control_prompt
            if not instruction or not instruction.strip():
                raise ValueError("voice_direction 模式需要 control_prompt 指令")
    elif mode == "voice_design":
        instruction = voice_design_prompt
        if not instruction or not instruction.strip():
            raise ValueError("voice_design 模式需要 voice_design_prompt 描述")

    # CFG 默认值与单条 handler 一致：指令类 4.0，其余 1.0
    if cfg_scale is None:
        cfg_scale = 4.0 if mode in ("voice_design", "voice_direction") else 1.0

    BREEZE_SERVICE_URL = f"http://{BREEZE_HOST}:{BREEZE_PORT}/generate"
    system_logger.info(f"【批量生成】Breeze 开始串行生成 | 数量: {count} | 模式: {mode}")

    import random
    base_seed = random.randint(0, 2**31 - 1)

    timeout = aiohttp.ClientTimeout(total=600)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】Breeze 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                # 抽卡：每条不同 seed，同文本同参数随机采样
                seed = base_seed + i

                form_data = aiohttp.FormData()
                form_data.add_field('text', text)
                form_data.add_field('mode', mode)
                form_data.add_field('cfg_scale', str(cfg_scale))
                form_data.add_field('seed', str(seed))
                if instruction:
                    form_data.add_field('instruction', instruction.strip())
                if ref_path:
                    form_data.add_field('ref_audio_path', ref_path)
                    form_data.add_field('ref_text', ref_text)

                async with session.post(BREEZE_SERVICE_URL, data=form_data) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        system_logger.error(f"【批量生成】Breeze 第 {i+1}/{count} 个失败(HTTP {response.status}): {error_text[:200]}")
                        continue
                    result = await response.json()
                    if not result.get("success"):
                        system_logger.error(f"【批量生成】Breeze 第 {i+1}/{count} 个失败: {result.get('detail')}")
                        continue

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    system_logger.error(f"【批量生成】Breeze 第 {i+1}/{count} 个音频文件不存在: {audio_path}")
                    continue

                filename = _generate_meaningful_filename(
                    "breeze", mode, text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                    instruct_prompt=instruction,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass
                _written_path = dest_path

                # 内容校验：不达标则删文件并跳过该条，不中断整批。
                # 指令类模式（voice_design/voice_direction）发音由指令控制，
                # 方言/风格化发音普通话 ASR 识别率骤降 → 用宽松 INSTRUCT 阈值
                # （与 CosyVoice instruct 同一先例）；指令含方言/外语关键词时
                # 模型按指令换语言读文本，普通话 ASR 必然全错 → 直接跳过
                _verify_thresh = None
                _verify_enabled = None
                if instruction and mode in ("voice_design", "voice_direction"):
                    from backend.config import AUDIO_VERIFY_INSTRUCT_THRESHOLD
                    _verify_thresh = AUDIO_VERIFY_INSTRUCT_THRESHOLD
                    if any(kw in instruction for kw in (
                            '粤语', '四川话', '东北话', '河南话', '陕西话', '台湾话',
                            '上海话', '闽南语', '湖南话', '湖北话', '客家话', '英语',
                            '法语', '日语', '韩语', '西班牙语', '方言', 'dialect',
                            'English', 'accent',
                    )):
                        _verify_enabled = False
                        system_logger.info(
                            f"【批量校验】Breeze 指令含方言/外语关键词，跳过 ASR 校验 | 指令='{instruction[:50]}'"
                        )
                if not await _verify_batch_audio_async(
                        dest_path, text, "Breeze", i, count,
                        threshold=_verify_thresh, enabled=_verify_enabled):
                    _written_path = None
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】Breeze 第 {i+1}/{count} 个完成 (seed={seed})")

            except Exception as e:
                system_logger.error(f"【批量生成】Breeze 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _batch_generate_mingtts(text: str, mode: str, count: int,
                                  speaker_id: str = None,
                                  style: str = None,
                                  instruction: str = None,
                                  emotion: str = None,
                                  dialect: str = None,
                                  ip: str = None,
                                  speed: str = None,
                                  pitch: str = None,
                                  volume: str = None,
                                  seed: int = None,
                                  progress_callback: Callable = None,
                                  cancel_check: Callable[[], bool] = None) -> Dict:
    """批量生成 Ming-3.0-tts 音频（逐条串行转发独立子服务，仅随机改变 seed 抽卡）

    Args:
        cancel_check: 可选的取消检查回调，返回 True 表示任务已被超时/取消，
                      应在每条之间调用以尽快跳出并释放 GPU。
    """
    from backend.services import get_speaker_by_id
    from backend.config import MINGTTS_HOST, MINGTTS_PORT

    audio_urls = []
    audio_files = []

    # 克隆模式解析参考音频；指令/控制类模式确定对应参数
    ref_path = None
    ref_text = None
    speaker_name = None
    if mode == "tts":
        if not speaker_id:
            raise ValueError("MingTTS tts 克隆模式需要 speaker_id")
        speaker = get_speaker_by_id(speaker_id)
        if not speaker:
            raise ValueError(f"说话人不存在: {speaker_id}")
        ref_path = speaker.get("audio_path")
        ref_text = speaker.get("reference_text", "")
        speaker_name = speaker.get("name")
        if not ref_path or not os.path.exists(ref_path):
            raise ValueError(f"参考音频不存在: {ref_path}")
        if not ref_text:
            raise ValueError(f"说话人 {speaker_name} 缺少参考文字稿（精确 transcript）")
    elif mode == "voice_design":
        if not style or not style.strip():
            raise ValueError("voice_design 模式需要 style 音色描述")
    elif mode == "freeform":
        if not instruction or not instruction.strip():
            raise ValueError("freeform 模式需要 instruction 指令")

    MINGTTS_SERVICE_URL = f"http://{MINGTTS_HOST}:{MINGTTS_PORT}/generate"
    system_logger.info(f"【批量生成】MingTTS 开始串行生成 | 数量: {count} | 模式: {mode}")

    import random
    base_seed = seed if seed is not None else random.randint(0, 2**31 - 1)

    timeout = aiohttp.ClientTimeout(total=600)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】MingTTS 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                # 抽卡：每条不同 seed，同文本同参数随机采样
                cur_seed = base_seed + i

                form_data = aiohttp.FormData()
                form_data.add_field('text', text)
                form_data.add_field('mode', mode)
                form_data.add_field('seed', str(cur_seed))
                if ref_path:
                    form_data.add_field('ref_audio_path', ref_path)
                    form_data.add_field('ref_text', ref_text)
                if mode == "voice_design":
                    form_data.add_field('style', style.strip())
                if mode == "freeform":
                    form_data.add_field('instruction', instruction.strip())
                if mode == "emotion":
                    form_data.add_field('emotion', emotion or '中性')
                if mode == "dialect":
                    form_data.add_field('dialect', dialect or 'cantonese')
                if mode == "ip":
                    form_data.add_field('ip', ip or '灵小柔')
                if mode == "basic":
                    if speed:
                        form_data.add_field('speed', str(speed))
                    if pitch:
                        form_data.add_field('pitch', str(pitch))
                    if volume:
                        form_data.add_field('volume', str(volume))

                async with session.post(MINGTTS_SERVICE_URL, data=form_data) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        system_logger.error(f"【批量生成】MingTTS 第 {i+1}/{count} 个失败(HTTP {response.status}): {error_text[:200]}")
                        continue
                    result = await response.json()
                    if not result.get("success"):
                        system_logger.error(f"【批量生成】MingTTS 第 {i+1}/{count} 个失败: {result.get('detail')}")
                        continue

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    system_logger.error(f"【批量生成】MingTTS 第 {i+1}/{count} 个音频文件不存在: {audio_path}")
                    continue

                filename = _generate_meaningful_filename(
                    "mingtts", mode, text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                    instruct_prompt=style or instruction or ip or emotion,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass
                _written_path = dest_path

                # 内容校验：方言模式输出必然非普通话，跳过；指令类模式用宽松阈值
                _verify_thresh = None
                _verify_enabled = None
                if mode == "dialect":
                    _verify_enabled = False
                elif mode in ("voice_design", "freeform"):
                    _instr = style or instruction or ""
                    from backend.config import AUDIO_VERIFY_INSTRUCT_THRESHOLD
                    _verify_thresh = AUDIO_VERIFY_INSTRUCT_THRESHOLD
                    if any(kw in _instr for kw in (
                            '粤语', '四川话', '东北话', '河南话', '陕西话', '台湾话',
                            '上海话', '闽南语', '湖南话', '湖北话', '客家话', '英语',
                            '法语', '日语', '韩语', '西班牙语', '方言', 'dialect',
                            'English', 'accent',
                    )):
                        _verify_enabled = False
                        system_logger.info(
                            f"【批量校验】MingTTS 指令含方言/外语关键词，跳过 ASR 校验 | 指令='{_instr[:50]}'"
                        )
                if not await _verify_batch_audio_async(
                        dest_path, text, "MingTTS", i, count,
                        threshold=_verify_thresh, enabled=_verify_enabled):
                    _written_path = None
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】MingTTS 第 {i+1}/{count} 个完成 (seed={cur_seed})")

            except Exception as e:
                system_logger.error(f"【批量生成】MingTTS 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _batch_generate_fcosyvoice(text: str, count: int,
                                     speaker_id: str = None,
                                     seed: int = None,
                                     progress_callback: Callable = None,
                                     cancel_check: Callable[[], bool] = None) -> Dict:
    """批量生成 Faster CosyVoice 音频（逐条串行转发独立子服务，仅随机改变 seed 抽卡）

    零样本克隆唯一模式：speaker_id 解析参考音频+精确文字稿，逐条内联传给
    8319 supervisor 的 /generate（透明转发 fcv 本体 /v1/audio/speech，
    未加载时先冷启动；声音注册表是服务内存缓存重启即失，不依赖）。

    Args:
        cancel_check: 可选的取消检查回调，返回 True 表示任务已被超时/取消，
                      应在每条之间调用以尽快跳出并释放 GPU。
    """
    from backend.services import get_speaker_by_id
    from backend.config import FCOSYVOICE_HOST, FCOSYVOICE_SUPERVISOR_PORT

    audio_urls = []
    audio_files = []
    errors = []

    if not speaker_id:
        raise ValueError("Faster CosyVoice 批量生成需要 speaker_id")
    speaker = get_speaker_by_id(speaker_id)
    if not speaker:
        raise ValueError(f"说话人不存在: {speaker_id}")
    ref_path = speaker.get("audio_path")
    ref_text = speaker.get("reference_text", "")
    speaker_name = speaker.get("name")
    if not ref_path or not os.path.exists(ref_path):
        raise ValueError(f"参考音频不存在: {ref_path}")
    if not ref_text:
        raise ValueError(f"说话人 {speaker_name} 缺少参考文字稿（精确 transcript）")

    FCV_SERVICE_URL = f"http://{FCOSYVOICE_HOST}:{FCOSYVOICE_SUPERVISOR_PORT}/generate"
    system_logger.info(f"【批量生成】Fcosyvoice 开始串行生成 | 数量: {count} | 说话人: {speaker_name}")

    import random
    base_seed = seed if seed is not None else random.randint(0, 2**31 - 1)

    timeout = aiohttp.ClientTimeout(total=600)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】Fcosyvoice 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                # 抽卡：每条不同 seed，同文本同参数随机采样
                cur_seed = base_seed + i

                payload = {
                    "input": text,
                    "ref_audio": ref_path,
                    "ref_text": ref_text,
                    "response_format": "wav",
                    "stream": False,
                    "seed": cur_seed,
                }
                async with session.post(FCV_SERVICE_URL, json=payload) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        system_logger.error(f"【批量生成】Fcosyvoice 第 {i+1}/{count} 个失败(HTTP {response.status}): {error_text[:200]}")
                        errors.append(f"第{i+1}个: HTTP {response.status} {_extract_error_detail(error_text)}")
                        continue
                    wav_bytes = await response.read()

                if not wav_bytes or len(wav_bytes) < 44:
                    system_logger.error(f"【批量生成】Fcosyvoice 第 {i+1}/{count} 个返回空 WAV")
                    errors.append(f"第{i+1}个: 服务返回空音频")
                    continue

                filename = _generate_meaningful_filename(
                    "fcosyvoice", "voice_clone", text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                with open(dest_path, 'wb') as f:
                    f.write(wav_bytes)
                _written_path = dest_path

                # 内容校验：普通话基准阈值（零样本克隆无指令控制，不放宽）
                if not await _verify_batch_audio_async(
                        dest_path, text, "Fcosyvoice", i, count):
                    _written_path = None
                    errors.append(f"第{i+1}个: 音频内容校验未通过")
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】Fcosyvoice 第 {i+1}/{count} 个完成 (seed={cur_seed})")

            except Exception as e:
                system_logger.error(f"【批量生成】Fcosyvoice 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files, "errors": errors}


def _batch_generate_fireredtts(text: str, mode: str, count: int,
                                speaker_id: str = None,
                                temperature: float = 0.9,
                                topk: int = 30,
                                progress_callback: Callable = None,
                                cancel_check: Callable[[], bool] = None) -> Dict:
    """批量生成 FireRedTTS2 音频（串行，直接调用引擎，无独立子服务）

    Args:
        cancel_check: 可选的取消检查回调，返回 True 表示任务已被超时/取消。
    """
    import torch
    import torchaudio
    from backend.engines import get_fireredtts2_model
    from backend.services import get_speaker_by_id
    from backend.core import cleanup_memory, log_gpu_memory_usage
    from backend.core.audio_utils import build_meaningful_filename

    audio_urls = []
    audio_files = []

    # 获取说话人信息（clone 模式需要）
    ref_path = None
    prompt_text = None
    speaker_name = None
    if mode == "clone" and speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            ref_path = speaker.get("audio_path")
            prompt_text = speaker.get("reference_text")
            speaker_name = speaker.get("name")
        if not ref_path or not os.path.exists(ref_path):
            raise ValueError(f"参考音频不存在: {ref_path}")
        if not prompt_text:
            raise ValueError("该说话人缺少参考文本，请在说话人管理中补充参考文本")
    elif mode == "clone" and not ref_path:
        raise ValueError("FireRedTTS 克隆模式需要提供 speaker_id")

    model = get_fireredtts2_model()

    for i in range(count):
        if cancel_check and cancel_check():
            system_logger.warning(f"【批量生成】FireRedTTS 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
            break

        try:
            if progress_callback:
                progress_callback(i, count)

            filename = build_meaningful_filename(
                "fireredtts", mode, text, speaker_name=speaker_name
            )
            # 批量时追加序号避免重名
            if count > 1:
                base, ext = os.path.splitext(filename)
                filename = f"{base}_{i+1}of{count}{ext}"
            audio_path = os.path.join(OUTPUTS_DIR, filename)

            if mode == "clone" and ref_path:
                audio = model.generate_monologue(
                    text=text, prompt_wav=ref_path, prompt_text=prompt_text,
                    temperature=temperature, topk=topk
                )
            else:  # random 模式
                audio = model.generate_monologue(
                    text=text, temperature=temperature, topk=topk
                )

            if hasattr(audio, 'cpu'):
                audio = audio.cpu()
            torchaudio.save(audio_path, audio, 24000)

            # 内容校验
            if not _verify_batch_audio(audio_path, text, "FireRedTTS", i, count):
                continue

            audio_urls.append(f"/audio/{filename}")
            audio_files.append(filename)
            system_logger.info(f"【批量生成】FireRedTTS 第 {i+1}/{count} 个完成")

        except Exception as e:
            system_logger.error(f"【批量生成】FireRedTTS 第 {i+1} 个失败: {e}")

    if progress_callback:
        progress_callback(count, count)

    if torch.cuda.is_available():
        cleanup_memory()
        log_gpu_memory_usage("FireRedTTS-Batch")

    return {"audio_urls": audio_urls, "audio_files": audio_files}


async def _generate_single_fireredtts3(
    session: "aiohttp.ClientSession",
    text: str,
    mode: str,
    index: int,
    count: int,
    ref_path: str = None,
    speaker_ref_text: str = None,
    voice_design_prompt: str = None,
    fireredtts3_url: str = "",
    language: str = None,
    n_timesteps: int = 10,
    inference_cfg: float = 2.0,
    seed: int = 1234,
    stop_threshold: float = 0.5,
    cross_fade_ms: float = 50.0,
) -> Dict:
    """单个 FireRedTTS3 生成任务（受信号量控制，并发=FIREREDTTS3_CONCURRENCY）"""
    import soundfile as sf
    import time as _time

    _t_enter = _time.time()
    async with fireredtts3_semaphore:
        _sem_wait = _time.time() - _t_enter
        try:
            data = {
                "text": text, "mode": mode,
                "language": language or "",
                "n_timesteps": str(n_timesteps),
                "inference_cfg": str(inference_cfg),
                "seed": str(seed),
                "stop_threshold": str(stop_threshold),
                "cross_fade_ms": str(cross_fade_ms),
            }
            if mode == "clone" and ref_path:
                data["ref_audio"] = ref_path
                data["ref_text"] = speaker_ref_text or ""
            elif mode == "voice_design" and voice_design_prompt:
                data["voice_design_prompt"] = voice_design_prompt

            timeout = aiohttp.ClientTimeout(total=180)
            _t_http_start = _time.time()
            async with session.post(fireredtts3_url, data=data, timeout=timeout) as response:
                _http_dur = _time.time() - _t_http_start
                if response.status != 200:
                    error_text = await response.text()
                    system_logger.error(
                        f"【批量生成】FireRedTTS3 第 {index+1}/{count} 个失败(HTTP {response.status}) "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s: {error_text}"
                    )
                    return {"success": False, "index": index}

                result = await response.json()
                if not result.get("success"):
                    system_logger.error(
                        f"【批量生成】FireRedTTS3 第 {index+1}/{count} 个合成失败 "
                        f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                    )
                    return {"success": False, "index": index}

                temp_audio_path = result.get("audio_path")
                if not temp_audio_path or not os.path.exists(temp_audio_path):
                    system_logger.error(
                        f"【批量生成】FireRedTTS3 第 {index+1}/{count} 个音频文件未生成"
                    )
                    return {"success": False, "index": index}

                _filename = _generate_meaningful_filename(
                    "fireredtts3", mode, text, index=index, batch_total=count,
                    instruct_prompt=voice_design_prompt,
                )
                output_path = os.path.join(OUTPUTS_DIR, _filename)
                audio_data, sample_rate = sf.read(temp_audio_path)
                sf.write(output_path, audio_data, samplerate=sample_rate)
                try:
                    os.remove(temp_audio_path)
                except Exception:
                    pass

                # 内容校验（需求2）：与 gptsovits/fishspeech 等其它引擎批量路径保持一致，
                # 校验失败则删除文件并剔除该条，避免内容不符的音频被下发。
                # voice_design 为风格化发音，用 INSTRUCT 宽松阈值，仅拦截明显生成错误。
                from backend.config import AUDIO_VERIFY_INSTRUCT_THRESHOLD
                _verify_thresh = AUDIO_VERIFY_INSTRUCT_THRESHOLD if mode == "voice_design" else None
                if not await _verify_batch_audio_async(
                        output_path, text, "FireRedTTS3", index, count, threshold=_verify_thresh):
                    return {"success": False, "index": index, "error": "verify_failed"}

                system_logger.info(
                    f"【批量生成】FireRedTTS3 第 {index+1}/{count} 个完成 "
                    f"信号量等待={_sem_wait:.1f}s HTTP={_http_dur:.1f}s"
                )
                return {"success": True, "index": index,
                        "audio_url": f"/audio/{_filename}", "audio_file": _filename}

        except Exception as e:
            system_logger.error(f"【批量生成】FireRedTTS3 第 {index+1}/{count} 个异常: {e}")
            return {"success": False, "index": index}


async def _batch_generate_fireredtts3(
    text: str, mode: str, count: int,
    speaker_id: str = None,
    voice_design_prompt: str = None,
    language: str = None,
    n_timesteps: int = 10,
    inference_cfg: float = 2.0,
    seed: int = 1234,
    stop_threshold: float = 0.5,
    cross_fade_ms: float = 50.0,
    progress_callback: Callable = None,
) -> Dict:
    """批量生成 FireRedTTS3 音频（仅 clone / voice_design 有意义；编辑类不支持批量）。

    使用异步并行生成，并发数由 FIREREDTTS3_CONCURRENCY 控制（默认 2）。
    """
    from backend.services import get_speaker_by_id
    from backend.config import FIREREDTTS3_HOST, FIREREDTTS3_PORT

    audio_urls = []
    audio_files = []
    SERVICE_URL = f"http://{FIREREDTTS3_HOST}:{FIREREDTTS3_PORT}/tts"

    # 克隆模式：取 speaker 参考音频
    ref_path = None
    speaker_ref_text = None
    if mode == "clone" and speaker_id:
        speaker = get_speaker_by_id(speaker_id)
        if speaker:
            ref_path = speaker.get("audio_path")
            speaker_ref_text = speaker.get("reference_text")

    system_logger.info(
        f"【批量生成】FireRedTTS3 开始并行生成 | 数量: {count} | 并发度: {FIREREDTTS3_CONCURRENCY}"
    )
    import time as _time
    _batch_start = _time.time()

    if progress_callback:
        progress_callback(0, count)

    timeout = aiohttp.ClientTimeout(total=180)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        pending = [
            _generate_single_fireredtts3(
                session=session, text=text, mode=mode, index=i, count=count,
                ref_path=ref_path, speaker_ref_text=speaker_ref_text,
                voice_design_prompt=voice_design_prompt,
                fireredtts3_url=SERVICE_URL, language=language,
                n_timesteps=n_timesteps, inference_cfg=inference_cfg, seed=seed,
                stop_threshold=stop_threshold, cross_fade_ms=cross_fade_ms,
            )
            for i in range(count)
        ]
        completed = 0
        for coro in asyncio.as_completed(pending):
            try:
                result = await coro
                if result.get("success"):
                    audio_urls.append(result["audio_url"])
                    audio_files.append(result["audio_file"])
            except Exception as e:
                system_logger.error(f"【批量生成】FireRedTTS3 任务异常: {e}")
            completed += 1
            if progress_callback:
                progress_callback(completed, count)

    success_count = len(audio_urls)
    _batch_dur = _time.time() - _batch_start
    _avg = (_batch_dur / count) if count else 0.0
    system_logger.info(
        f"【批量生成】FireRedTTS3 完成 | 成功: {success_count}/{count} 总耗时={_batch_dur:.1f}s "
        f"平均={_avg:.1f}s/条 并发度={FIREREDTTS3_CONCURRENCY}"
    )

    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files}



async def _batch_generate_drama3(text: str, mode: str, count: int,
                                 speaker_id: str = None,
                                 seed: int = None,
                                 temperature: float = None,
                                 top_p: float = None,
                                 progress_callback: Callable = None,
                                 cancel_check: Callable[[], bool] = None) -> Dict:
    """批量生成 Drama 3 音频（逐条串行转发 8320 supervisor，仅随机改变 seed 抽卡）

    Drama 3（Fish Audio）两模式：
      tts_plain   纯文本合成（无参考，内置音色）
      voice_clone 语音克隆（speaker_id 解析参考音频+精确文字稿）
    与 fcosyvoice 批量同构：supervisor 的 /generate 未加载时先冷启动
    （~3-8 分钟），逐条内联传参考音频本地路径（内网可信部署）。
    """
    from backend.services import get_speaker_by_id
    from backend.config import DRAMA3_HOST, DRAMA3_SUPERVISOR_PORT

    audio_urls = []
    audio_files = []
    errors = []

    # 克隆模式解析参考音频
    ref_path = None
    ref_text = None
    speaker_name = None
    if mode == "voice_clone":
        if not speaker_id:
            raise ValueError("Drama 3 批量克隆需要 speaker_id")
        speaker = get_speaker_by_id(speaker_id)
        if not speaker:
            raise ValueError(f"说话人不存在: {speaker_id}")
        ref_path = speaker.get("audio_path")
        ref_text = speaker.get("reference_text", "")
        speaker_name = speaker.get("name")
        if not ref_path or not os.path.exists(ref_path):
            raise ValueError(f"参考音频不存在: {ref_path}")
        if not ref_text:
            raise ValueError(f"说话人 {speaker_name} 缺少参考文字稿（精确 transcript）")

    DRAMA3_SERVICE_URL = f"http://{DRAMA3_HOST}:{DRAMA3_SUPERVISOR_PORT}/generate"
    system_logger.info(f"【批量生成】Drama3 开始串行生成 | 数量: {count} | 模式: {mode}"
                       + (f" | 说话人: {speaker_name}" if speaker_name else ""))

    import random
    base_seed = seed if seed is not None else random.randint(0, 2**31 - 1)

    # 覆盖懒加载冷启动（~3-8 分钟）+ 逐条生成
    timeout = aiohttp.ClientTimeout(total=1200)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】Drama3 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                # 抽卡：每条不同 seed，同文本同参数随机采样
                cur_seed = base_seed + i

                payload = {
                    "input": text,
                    "response_format": "wav",
                    "stream": False,
                    "seed": cur_seed,
                }
                if temperature is not None:
                    payload["temperature"] = temperature
                if top_p is not None:
                    payload["top_p"] = top_p
                if ref_path:
                    payload["references"] = [{"audio_path": ref_path, "text": ref_text}]

                async with session.post(DRAMA3_SERVICE_URL, json=payload) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        system_logger.error(f"【批量生成】Drama3 第 {i+1}/{count} 个失败(HTTP {response.status}): {error_text[:200]}")
                        errors.append(f"第{i+1}个: HTTP {response.status} {_extract_error_detail(error_text)}")
                        continue
                    wav_bytes = await response.read()

                if not wav_bytes or len(wav_bytes) < 44:
                    system_logger.error(f"【批量生成】Drama3 第 {i+1}/{count} 个返回空 WAV")
                    errors.append(f"第{i+1}个: 服务返回空音频")
                    continue

                filename = _generate_meaningful_filename(
                    "drama3", mode, text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                with open(dest_path, 'wb') as f:
                    f.write(wav_bytes)
                _written_path = dest_path

                # 内容校验：普通话基准阈值（ Drama 3 无指令控制，不放宽）
                if not await _verify_batch_audio_async(
                        dest_path, text, "Drama3", i, count):
                    _written_path = None
                    errors.append(f"第{i+1}个: 音频内容校验未通过")
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】Drama3 第 {i+1}/{count} 个完成 (seed={cur_seed})")

            except Exception as e:
                system_logger.error(f"【批量生成】Drama3 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files, "errors": errors}


async def _batch_generate_higgs(text: str, mode: str, count: int,
                                speaker_id: str = None,
                                seed: int = None,
                                temperature: float = None,
                                top_p: float = None,
                                progress_callback: Callable = None,
                                cancel_check: Callable[[], bool] = None) -> Dict:
    """批量生成 Higgs TTS 3 音频（逐条串行转发 8324 supervisor，仅随机改变 seed 抽卡）

    Higgs TTS 3（Boson AI）三模式（API 层面同构，控制 token 拼在 text 里）：
      tts_plain   纯文本合成（无参考）
      control     行内控制 token（前端已拼进 text，转发方式同 tts_plain）
      voice_clone 语音克隆（speaker_id 解析参考音频；ref_text 可选不强制）
    与 drama3 批量同构：supervisor 的 /generate 未加载时先冷启动
    （首次 ~13 分钟——triton autotune + CUDA graph capture），
    逐条内联传参考音频本地路径（内网可信部署）。
    """
    import re as _re
    from backend.services import get_speaker_by_id
    from backend.config import HIGGS_HOST, HIGGS_SUPERVISOR_PORT

    audio_urls = []
    audio_files = []
    errors = []

    # 克隆模式解析参考音频
    ref_path = None
    ref_text = None
    speaker_name = None
    if mode == "voice_clone":
        if not speaker_id:
            raise ValueError("Higgs TTS 3 批量克隆需要 speaker_id")
        speaker = get_speaker_by_id(speaker_id)
        if not speaker:
            raise ValueError(f"说话人不存在: {speaker_id}")
        ref_path = speaker.get("audio_path")
        ref_text = speaker.get("reference_text", "")
        speaker_name = speaker.get("name")
        if not ref_path or not os.path.exists(ref_path):
            raise ValueError(f"参考音频不存在: {ref_path}")

    # control 模式：ASR 校验按剥离 token 后的文本比对
    verify_text = _re.sub(r"<\|[^|>]*\|>", "", text).strip() or text

    HIGGS_SERVICE_URL = f"http://{HIGGS_HOST}:{HIGGS_SUPERVISOR_PORT}/generate"
    system_logger.info(f"【批量生成】Higgs TTS 3 开始串行生成 | 数量: {count} | 模式: {mode}"
                       + (f" | 说话人: {speaker_name}" if speaker_name else ""))

    import random
    base_seed = seed if seed is not None else random.randint(0, 2**31 - 1)

    # 覆盖懒加载冷启动（首次 ~13 分钟）+ 逐条生成
    timeout = aiohttp.ClientTimeout(total=1500)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】Higgs TTS 3 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                # 抽卡：每条不同 seed，同文本同参数随机采样
                cur_seed = base_seed + i

                payload = {
                    "input": text,
                    "response_format": "wav",
                    "stream": False,
                    "seed": cur_seed,
                }
                if temperature is not None:
                    payload["temperature"] = temperature
                if top_p is not None:
                    payload["top_p"] = top_p
                if ref_path:
                    payload["ref_audio"] = ref_path
                    if ref_text:
                        payload["ref_text"] = ref_text

                async with session.post(HIGGS_SERVICE_URL, json=payload) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        system_logger.error(f"【批量生成】Higgs TTS 3 第 {i+1}/{count} 个失败(HTTP {response.status}): {error_text[:200]}")
                        errors.append(f"第{i+1}个: HTTP {response.status} {_extract_error_detail(error_text)}")
                        continue
                    wav_bytes = await response.read()

                if not wav_bytes or len(wav_bytes) < 44:
                    system_logger.error(f"【批量生成】Higgs TTS 3 第 {i+1}/{count} 个返回空 WAV")
                    errors.append(f"第{i+1}个: 服务返回空音频")
                    continue

                filename = _generate_meaningful_filename(
                    "higgs", mode, text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                with open(dest_path, 'wb') as f:
                    f.write(wav_bytes)
                _written_path = dest_path

                # 内容校验：普通话基准阈值（control 模式按剥离 token 后文本）
                if not await _verify_batch_audio_async(
                        dest_path, verify_text, "HiggsTTS3", i, count):
                    _written_path = None
                    errors.append(f"第{i+1}个: 音频内容校验未通过")
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】Higgs TTS 3 第 {i+1}/{count} 个完成 (seed={cur_seed})")

            except Exception as e:
                system_logger.error(f"【批量生成】Higgs TTS 3 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    # 报告最终进度
    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files, "errors": errors}


async def _batch_generate_audiocpp(model: str, text: str, mode: str, count: int,
                                   speaker_id: str = None,
                                   extra_params: Dict = None,
                                   progress_callback: Callable = None,
                                   cancel_check: Callable[[], bool] = None) -> Dict:
    """批量生成 audio.cpp 引擎音频（逐条串行转发 8390，每条不同 seed 抽卡）

    复用 handle_audiocpp_task 的请求构建逻辑（family 白名单/克隆参考解析/引擎特化），
    仅追加抽卡 seed。对话类模式（vibevoice 播客 / mossttsd 对白）语义上不适合抽卡，
    前端 batchModes 不声明即不会走到这里。
    """
    from types import SimpleNamespace
    from backend.config import AUDIOCPP_HOST, AUDIOCPP_PORT
    from backend.task_handlers import _build_audiocpp_request
    from backend.services import get_speaker_by_id  # noqa: F401（构建函数内部使用）

    import random
    base_seed = random.randint(0, 2**31 - 1)

    audio_urls = []
    audio_files = []
    errors = []

    SPEECH_URL = f"http://{AUDIOCPP_HOST}:{AUDIOCPP_PORT}/v1/audio/speech"
    system_logger.info(f"【批量生成】audio.cpp({model}) 开始串行生成 | 数量: {count} | 模式: {mode}")

    # 逐条构建 payload（同一 seed 仅注入差异，其余交给 _build_audiocpp_request 保证 family 白名单）
    timeout = aiohttp.ClientTimeout(total=1200)  # 覆盖懒加载冷启动 + 逐条生成
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for i in range(count):
            if cancel_check and cancel_check():
                system_logger.warning(f"【批量生成】audio.cpp({model}) 任务已被取消/超时，在第 {i+1}/{count} 个处中止")
                break

            _written_path = None
            try:
                if progress_callback:
                    progress_callback(i, count)

                fake_task = SimpleNamespace(model=model, mode=mode, text=text,
                                            params=dict(extra_params or {}))
                payload, speaker_name = _build_audiocpp_request(fake_task, fake_task.params)
                payload["seed"] = base_seed + i  # 抽卡：每条不同 seed

                # OOM 时自动卸载驻留模型重试（audio.cpp 不主动驱逐已加载模型）
                from backend.task_handlers import _audiocpp_speak_with_oom_retry
                try:
                    wav_bytes = await _audiocpp_speak_with_oom_retry(session, SPEECH_URL, payload)
                except Exception as e:
                    error_text = str(e)
                    system_logger.error(
                        f"【批量生成】audio.cpp({model}) 第 {i+1}/{count} 个失败: {error_text[:200]}")
                    errors.append(f"第{i+1}个: {_extract_error_detail(error_text)}")
                    continue

                if not wav_bytes or len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF":
                    system_logger.error(f"【批量生成】audio.cpp({model}) 第 {i+1}/{count} 个返回空/异常 WAV")
                    errors.append(f"第{i+1}个: 服务返回空音频")
                    continue

                filename = _generate_meaningful_filename(
                    model, mode, text, index=i, batch_total=count,
                    speaker_name=speaker_name,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                with open(dest_path, 'wb') as f:
                    f.write(wav_bytes)
                _written_path = dest_path

                # 内容校验：与单条共用同一套策略（风格化阈值/AuK 模板剥离/英文引擎禁用）
                from backend.core.audio_utils import audiocpp_verify_policy
                verify_text, verify_threshold, verify_enabled = audiocpp_verify_policy(model, mode, text)

                if not await _verify_batch_audio_async(
                        dest_path, verify_text, f"audio.cpp({model})", i, count,
                        threshold=verify_threshold, enabled=verify_enabled):
                    _written_path = None
                    errors.append(f"第{i+1}个: 音频内容校验未通过")
                    continue

                _written_path = None
                audio_urls.append(f"/audio/{filename}")
                audio_files.append(filename)
                system_logger.info(f"【批量生成】audio.cpp({model}) 第 {i+1}/{count} 个完成 (seed={base_seed+i})")

            except Exception as e:
                system_logger.error(f"【批量生成】audio.cpp({model}) 第 {i+1} 个失败: {e}")
                if _written_path and os.path.exists(_written_path):
                    try:
                        os.remove(_written_path)
                    except OSError:
                        pass

    if progress_callback:
        progress_callback(count, count)

    return {"audio_urls": audio_urls, "audio_files": audio_files, "errors": errors}
