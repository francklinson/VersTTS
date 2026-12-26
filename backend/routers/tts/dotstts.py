#!/usr/bin/env python3
"""
dots.tts 路由 — 转发独立子服务（模型已拆出主进程）
"""

import time
import os

from fastapi import APIRouter, Form, Request, HTTPException
from typing import Optional

from backend.logger_config import OperationLogger, system_logger
from backend.models import TTSResponse
from backend.services import get_speaker_by_id
from backend.core import audio_to_base64

router = APIRouter()


@router.post("/")
async def tts_dotstts(
        request: Request,
        text: str = Form(...),
        mode: str = Form("voice_clone"),
        clone_speaker_id: Optional[str] = Form(None),
        language: Optional[str] = Form(None),
        num_steps: int = Form(16),
        guidance_scale: float = Form(1.2),
        speaker_scale: float = Form(1.5),
        output_format: str = Form("url")
):
    """dots.tts 语音合成 - 支持连续自回归+流匹配的TTS系统"""
    import aiohttp
    start_time = time.time()
    client_ip = request.client.host if request.client else "unknown"

    system_logger.info(f"【dots.tts】请求开始 | 模式: {mode} | 客户端: {client_ip} | 文本: {text[:50]}...")

    try:
        from backend.config import DOTSTTS_HOST, DOTSTTS_PORT
        from backend.task_handlers import _check_subservice_health
        await _check_subservice_health(
            DOTSTTS_HOST, DOTSTTS_PORT,
            "dots.tts", "./start_server.sh start-dotstts"
        )

        # 获取说话人信息（如果提供了clone_speaker_id）
        ref_path = None
        ref_text = None
        speaker_name = None
        if clone_speaker_id:
            speaker = get_speaker_by_id(clone_speaker_id)
            if not speaker:
                raise HTTPException(status_code=404, detail=f"说话人不存在: {clone_speaker_id}")
            ref_path = speaker.get("audio_path")
            ref_text = speaker.get("reference_text")
            speaker_name = speaker.get("name")
            if not ref_path or not os.path.exists(ref_path):
                raise HTTPException(status_code=404, detail=f"参考音频文件不存在: {ref_path}")

        form_data = aiohttp.FormData()
        form_data.add_field('text', text)
        form_data.add_field('mode', mode)
        form_data.add_field('num_steps', str(num_steps))
        form_data.add_field('guidance_scale', str(guidance_scale))
        form_data.add_field('speaker_scale', str(speaker_scale))

        if language:
            form_data.add_field('language', language)
        if ref_path:
            form_data.add_field('prompt_audio_path', ref_path)
        if ref_text:
            form_data.add_field('prompt_text', ref_text)

        url = f"http://{DOTSTTS_HOST}:{DOTSTTS_PORT}/tts"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise HTTPException(status_code=500, detail=f"dots.tts服务错误: {error_text[:300]}")
                result = await response.json()
                if not result.get("success"):
                    raise HTTPException(status_code=500, detail=result.get("detail", "dots.tts生成失败"))

        audio_path = result.get('audio_path')
        sr = result.get('sample_rate', 48000)
        if not audio_path or not os.path.exists(audio_path):
            raise HTTPException(status_code=500, detail=f"dots.tts返回的音频文件不存在: {audio_path}")

        total_duration = time.time() - start_time
        OperationLogger.log_tts_request("dots.tts", text, {"mode": mode}, total_duration, "成功")
        system_logger.info(f"【dots.tts】请求完成 | 总耗时: {total_duration:.3f}s | 输出: {audio_path}")

        if output_format == "base64":
            audio_b64 = audio_to_base64(audio_path)
            return TTSResponse(
                success=True,
                message="合成成功",
                audio_base64=audio_b64,
                sample_rate=sr
            )
        else:
            return TTSResponse(
                success=True,
                message="合成成功",
                audio_url=f"/audio/{os.path.basename(audio_path)}",
                sample_rate=sr
            )

    except HTTPException:
        raise
    except Exception as e:
        total_duration = time.time() - start_time
        OperationLogger.log_error("dots.tts合成错误", str(e))
        OperationLogger.log_tts_request("dots.tts", text, {"mode": mode}, total_duration, f"失败: {str(e)}")
        system_logger.error(f"【dots.tts】合成错误: {e}")
        raise HTTPException(status_code=500, detail=str(e))
