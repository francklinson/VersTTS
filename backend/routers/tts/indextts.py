#!/usr/bin/env python3
"""
IndexTTS 路由 — 转发独立子服务（模型已拆出主进程）
"""

import time
import os
from datetime import datetime
from fastapi import APIRouter, Form, Request, HTTPException, UploadFile, File
from typing import Optional

from backend.config import OUTPUTS_DIR
from backend.logger_config import OperationLogger, system_logger
from backend.models import TTSResponse
from backend.services import get_speaker_by_id
from backend.core import audio_to_base64
from backend.core.audio_utils import build_meaningful_filename

router = APIRouter()


@router.post("/")
async def tts_indextts(
        request: Request,
        text: str = Form(...),
        mode: str = Form("free"),
        prompt_wav: Optional[UploadFile] = File(None),
        emotion_text: Optional[str] = Form(None),
        clone_speaker_id: Optional[str] = Form(None),
        temperature: float = Form(0.8),
        top_p: float = Form(0.8),
        top_k: int = Form(30),
        emo_alpha: float = Form(0.6),
        output_format: str = Form("url")
):
    """IndexTTS2语音合成 - 支持说话人管理模块

    参数:
    - clone_speaker_id: 说话人管理中的说话人ID，优先使用
    - prompt_wav: 直接上传参考音频（当clone_speaker_id为空时使用）
    - emotion_text: 情感描述文本（可选）
    """
    import aiohttp
    ref_path = None
    is_temp = False
    speaker = None
    start_time = time.time()
    client_ip = request.client.host if request.client else "unknown"

    try:
        from backend.config import INDEXTTS_HOST, INDEXTTS_PORT
        from backend.task_handlers import _check_subservice_health
        await _check_subservice_health(
            INDEXTTS_HOST, INDEXTTS_PORT,
            "IndexTTS", "./start_server.sh start-indextts"
        )

        OperationLogger.log_api_request("/tts/indextts", "POST", {
            "text_preview": text[:50],
            "mode": mode,
            "clone_speaker_id": clone_speaker_id
        }, client_ip)

        system_logger.info(f"【IndexTTS2】请求 | 模式: {mode} | 文本: {text[:50]}...")

        # 方式1: 优先使用clone_speaker_id从说话人管理模块获取音频
        if clone_speaker_id:
            speaker = get_speaker_by_id(clone_speaker_id)
            if not speaker:
                raise HTTPException(status_code=404, detail=f"说话人不存在: {clone_speaker_id}")

            ref_path = speaker.get("audio_path")
            if not ref_path or not os.path.exists(ref_path):
                raise HTTPException(status_code=404, detail=f"说话人音频文件不存在: {ref_path}")

        # 方式2: 兼容旧版本，使用上传的参考音频
        elif prompt_wav:
            ref_path = f"uploads/indextts_ref_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.wav"
            with open(ref_path, "wb") as f:
                f.write(await prompt_wav.read())
            is_temp = True

        else:
            raise HTTPException(status_code=400, detail="需要提供clone_speaker_id（说话人ID）或prompt_wav（参考音频）")

        form_data = aiohttp.FormData()
        form_data.add_field('text', text)
        form_data.add_field('spk_audio_prompt', ref_path)
        form_data.add_field('temperature', str(temperature))
        form_data.add_field('top_p', str(top_p))
        form_data.add_field('top_k', str(top_k))
        if emotion_text and emotion_text.strip():
            form_data.add_field('emotion_text', emotion_text)
            form_data.add_field('emo_alpha', str(emo_alpha))

        url = f"http://{INDEXTTS_HOST}:{INDEXTTS_PORT}/tts"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise HTTPException(status_code=500, detail=f"IndexTTS服务错误: {error_text[:300]}")
                result = await response.json()
                if not result.get("success"):
                    raise HTTPException(status_code=500, detail=result.get("detail", "IndexTTS生成失败"))

        audio_path = result.get('audio_path')
        if not audio_path or not os.path.exists(audio_path):
            raise HTTPException(status_code=500, detail=f"IndexTTS返回的音频文件不存在: {audio_path}")

        # 清理临时上传文件
        if is_temp and ref_path and os.path.exists(ref_path):
            os.remove(ref_path)
            system_logger.info(f"【IndexTTS2】清理临时文件: {ref_path}")

        # 使用有意义的文件名并复制到 outputs 目录
        _spk_name = speaker.get("name") if speaker else None
        _filename = build_meaningful_filename(
            "indextts", mode, text, speaker_name=_spk_name, instruct_prompt=emotion_text
        )
        dest_path = os.path.join(OUTPUTS_DIR, _filename)
        import shutil
        shutil.copy2(audio_path, dest_path)

        total_duration = time.time() - start_time
        OperationLogger.log_tts_request("IndexTTS", text, {
            "mode": mode,
            "emotion_text": emotion_text
        }, total_duration, "成功")

        if output_format == "base64":
            audio_b64 = audio_to_base64(dest_path)
            return TTSResponse(
                success=True,
                message="合成成功",
                audio_base64=audio_b64,
                sample_rate=22050
            )
        else:
            return TTSResponse(
                success=True,
                message="合成成功",
                audio_url=f"/audio/{_filename}",
                sample_rate=22050
            )

    except HTTPException:
        raise
    except Exception as e:
        total_duration = time.time() - start_time
        OperationLogger.log_error("IndexTTS合成错误", str(e))
        OperationLogger.log_tts_request("IndexTTS", text, {}, total_duration, f"失败: {str(e)}")
        system_logger.error(f"【IndexTTS2】错误: {e}")
        raise HTTPException(status_code=500, detail=str(e))
