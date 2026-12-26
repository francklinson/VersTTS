#!/usr/bin/env python3
"""
VoxCPM 路由
"""

import time
import os
from datetime import datetime
from fastapi import APIRouter, Form, Request, HTTPException, UploadFile, File
from typing import Optional

from backend.logger_config import OperationLogger, system_logger
from backend.models import TTSResponse
from backend.config import OUTPUTS_DIR
from backend.services import get_speaker_by_id
from backend.core import audio_to_base64
from backend.core.audio_utils import build_meaningful_filename as _build_filename

router = APIRouter()


@router.post("/")
async def tts_voxcpm(
        request: Request,
        text: str = Form(...),
        mode: str = Form("base"),
        ref_audio: Optional[UploadFile] = File(None),
        ref_text: Optional[str] = Form(None),
        voice_design_prompt: Optional[str] = Form(None),
        clone_speaker_id: Optional[str] = Form(None),
        control_prompt: Optional[str] = Form(None),  # clone模式的控制指令
        cfg_value: float = Form(2.0),
        inference_timesteps: int = Form(10),
        output_format: str = Form("url")
):
    """VoxCPM语音合成 - 转发独立子服务（模型已拆出主进程）"""
    import aiohttp
    ref_path = None
    temp_upload_path = None
    start_time = time.time()
    client_ip = request.client.host if request.client else "unknown"

    system_logger.info(f"【VoxCPM】请求开始 | 模式: {mode} | 客户端: {client_ip} | 文本: {text[:50]}...")

    try:
        from backend.config import VOXCPM_HOST, VOXCPM_PORT
        from backend.task_handlers import _check_subservice_health
        await _check_subservice_health(
            VOXCPM_HOST, VOXCPM_PORT,
            "VoxCPM", "./start_server.sh start-voxcpm"
        )

        # 获取说话人信息（如果提供了clone_speaker_id）
        speaker = None
        speaker_ref_text = None
        if clone_speaker_id:
            speaker = get_speaker_by_id(clone_speaker_id)
            if not speaker:
                raise HTTPException(status_code=404, detail=f"说话人不存在: {clone_speaker_id}")
            ref_path = speaker.get("audio_path")
            speaker_ref_text = speaker.get("reference_text")
            if not ref_path or not os.path.exists(ref_path):
                raise HTTPException(status_code=404, detail=f"参考音频文件不存在: {ref_path}")

        # 兼容旧版：如果直接上传了参考音频
        if ref_audio and mode in ["clone", "ultimate_clone"]:
            temp_upload_path = f"uploads/voxcpm_ref_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.wav"
            with open(temp_upload_path, "wb") as f:
                f.write(await ref_audio.read())
            ref_path = temp_upload_path

        form_data = aiohttp.FormData()
        form_data.add_field('text', text)
        form_data.add_field('mode', mode)
        form_data.add_field('cfg_value', str(cfg_value))
        form_data.add_field('inference_timesteps', str(inference_timesteps))

        if ref_path:
            form_data.add_field('reference_wav_path', ref_path)
        # 参考文本：说话人参考文本优先，其次表单 ref_text
        prompt_text = speaker_ref_text or ref_text
        if prompt_text:
            form_data.add_field('prompt_text', prompt_text)
        if control_prompt:
            form_data.add_field('control_prompt', control_prompt)
        if voice_design_prompt:
            form_data.add_field('voice_design_prompt', voice_design_prompt)

        url = f"http://{VOXCPM_HOST}:{VOXCPM_PORT}/tts"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise HTTPException(status_code=500, detail=f"VoxCPM服务错误: {error_text[:300]}")
                result = await response.json()
                if not result.get("success"):
                    raise HTTPException(status_code=500, detail=result.get("detail", "VoxCPM生成失败"))

        audio_path = result.get('audio_path')
        sr = result.get('sample_rate', 48000)
        if not audio_path or not os.path.exists(audio_path):
            raise HTTPException(status_code=500, detail=f"VoxCPM返回的音频文件不存在: {audio_path}")

        # 使用有意义的文件名并复制到 outputs 目录
        speaker_name_val = speaker.get('name') if speaker else None
        filename = _build_filename("voxcpm", mode, text,
                                    speaker_name=speaker_name_val,
                                    instruct_prompt=(control_prompt or voice_design_prompt))
        dest_path = os.path.join(OUTPUTS_DIR, filename)
        import shutil
        shutil.copy2(audio_path, dest_path)

        total_duration = time.time() - start_time
        OperationLogger.log_tts_request("VoxCPM", text, {"mode": mode}, total_duration, "成功")
        system_logger.info(f"【VoxCPM】请求完成 | 总耗时: {total_duration:.3f}s | 输出: {dest_path}")

        if output_format == "base64":
            audio_b64 = audio_to_base64(dest_path)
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
                audio_url=f"/audio/{filename}",
                sample_rate=sr
            )

    except HTTPException:
        raise
    except Exception as e:
        total_duration = time.time() - start_time
        OperationLogger.log_error("VoxCPM合成错误", str(e))
        OperationLogger.log_tts_request("VoxCPM", text, {"mode": mode}, total_duration, f"失败: {str(e)}")
        system_logger.error(f"【VoxCPM】合成错误: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        # 清理临时上传的文件
        if temp_upload_path and os.path.exists(temp_upload_path):
            os.remove(temp_upload_path)
            system_logger.info(f"【VoxCPM】清理临时文件: {temp_upload_path}")
