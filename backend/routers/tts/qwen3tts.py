#!/usr/bin/env python3
"""
Qwen3-TTS 路由
"""

import os
import time
from fastapi import APIRouter, Form, Request, HTTPException, UploadFile, File
from typing import Optional

from backend.logger_config import OperationLogger, system_logger
from backend.models import TTSResponse, Qwen3TTSModelStatus
from backend.services import load_speakers_db
from backend.core import audio_to_base64

router = APIRouter()


@router.post("/")
async def tts_qwen3tts(
        request: Request,
        text: str = Form(...),
        language: str = Form("zh"),
        model_size: str = Form("1.7B"),
        mode: str = Form("voice_clone"),
        # 注意：0.6B模型已弃用，传入任意值都将使用1.7B模型
        speaker: Optional[str] = Form(None),
        clone_speaker_id: Optional[str] = Form(None),
        ref_audio: Optional[str] = Form(None),
        ref_text: Optional[str] = Form(None),
        voice_design_prompt: Optional[str] = Form(None),
        instruct_text: Optional[str] = Form(None),
        x_vector_only_mode: bool = Form(False),
        output_format: str = Form("url")
):
    """Qwen3-TTS语音合成 — 转发独立子服务（模型已拆出主进程）"""
    import aiohttp
    start_time = time.time()
    client_ip = request.client.host if request.client else "unknown"

    system_logger.info(f"【Qwen3-TTS】请求开始 | 模式: {mode} | 客户端: {client_ip} | 文本: {text[:50]}...")

    try:
        from backend.config import QWEN3TTS_HOST, QWEN3TTS_PORT
        from backend.task_handlers import _check_subservice_health
        await _check_subservice_health(
            QWEN3TTS_HOST, QWEN3TTS_PORT,
            "Qwen3-TTS", "./start_server.sh start-qwen3tts"
        )

        # 解析说话人参考音频（voice_clone 模式）
        ref_path = None
        ref_text_to_use = ref_text
        spk_name = speaker
        if mode == "voice_clone":
            if clone_speaker_id:
                db = load_speakers_db()
                speaker_data = None
                for s in db.get("speakers", []):
                    if s["id"] == clone_speaker_id:
                        speaker_data = s
                        break
                if not speaker_data:
                    raise HTTPException(status_code=404, detail=f"说话人不存在: {clone_speaker_id}")
                ref_path = speaker_data.get("audio_path")
                spk_name = speaker_data.get('name')
                ref_text_to_use = speaker_data.get("reference_text", "")
                if not ref_path or not os.path.exists(ref_path):
                    raise HTTPException(status_code=404, detail=f"说话人音频文件不存在: {ref_path}")
            elif ref_audio and os.path.exists(ref_audio):
                ref_path = ref_audio

        form_data = aiohttp.FormData()
        form_data.add_field('text', text)
        form_data.add_field('mode', mode)
        if spk_name:
            form_data.add_field('speaker', spk_name)
        if instruct_text:
            form_data.add_field('instruct_text', instruct_text)
        if voice_design_prompt:
            form_data.add_field('voice_design_prompt', voice_design_prompt)
        if ref_path:
            form_data.add_field('ref_audio_path', ref_path)
        if ref_text_to_use:
            form_data.add_field('ref_text', ref_text_to_use)
        # 透传受控参数（此前声明了却丢弃，调用方以为生效实际被忽略）
        if language and language != "zh":
            form_data.add_field('language', language)
        if x_vector_only_mode:
            form_data.add_field('x_vector_only_mode', 'true')

        url = f"http://{QWEN3TTS_HOST}:{QWEN3TTS_PORT}/tts"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise HTTPException(status_code=500, detail=f"Qwen3-TTS服务错误: {error_text[:300]}")
                result = await response.json()
                if not result.get("success"):
                    raise HTTPException(status_code=500, detail=result.get("detail", "Qwen3-TTS生成失败"))

        audio_path = result.get('audio_path')
        sr = result.get('sample_rate', 24000)
        if not audio_path or not os.path.exists(audio_path):
            raise HTTPException(status_code=500, detail=f"Qwen3-TTS返回的音频文件不存在: {audio_path}")

        total_duration = time.time() - start_time
        OperationLogger.log_tts_request("Qwen3-TTS", text, {"mode": mode}, total_duration, "成功")
        system_logger.info(f"【Qwen3-TTS】请求完成 | 总耗时: {total_duration:.3f}s | 输出: {audio_path}")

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
                audio_url=f"/audio/{audio_path.split('/')[-1]}",
                sample_rate=sr
            )

    except HTTPException:
        raise
    except Exception as e:
        total_duration = time.time() - start_time
        OperationLogger.log_error("Qwen3-TTS合成错误", str(e))
        OperationLogger.log_tts_request("Qwen3-TTS", text, {"mode": mode}, total_duration, f"失败: {str(e)}")
        system_logger.error(f"【Qwen3-TTS】错误: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/status")
async def qwen3tts_status():
    """获取Qwen3-TTS模型状态——探测真实子服务。

    旧实现按主进程 transformers 版本号判断「模型可用」，但模型早已拆到
    独立子服务（用自己的 venv），主进程版本与真实可用性无关，会给前端
    一个与事实脱节的绿灯。改为直接探测子服务 /health。
    """
    try:
        import aiohttp
        from backend.config import QWEN3TTS_HOST, QWEN3TTS_PORT
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.get(
                    f"http://{QWEN3TTS_HOST}:{QWEN3TTS_PORT}/health") as resp:
                healthy = resp.status == 200
                detail = {} if not healthy else await resp.json()

        return Qwen3TTSModelStatus(
            available=healthy,
            model_size="1.7B (仅支持)",
            model_type="Base/CustomVoice/VoiceDesign",
            transformers_version=None,
            meets_requirement=healthy,
            message="子服务在线" if healthy
            else f"子服务无响应（{QWEN3TTS_HOST}:{QWEN3TTS_PORT}），"
                 f"启动: ./start_server.sh start-qwen3tts"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取状态失败: {str(e)}")


@router.get("/speakers")
async def get_qwen3tts_speakers():
    """获取Qwen3-TTS可用的预设音色列表"""
    speakers = [
        {"id": "vivian", "name": "Vivian", "gender": "female", "description": "温柔女声"},
        {"id": "serena", "name": "Serena", "gender": "female", "description": "活泼女声"},
        {"id": "uncle_fu", "name": "Uncle Fu", "gender": "male", "description": "稳重男声"},
        {"id": "dylan", "name": "Dylan", "gender": "male", "description": "阳光男声"},
        {"id": "eric", "name": "Eric", "gender": "male", "description": "成熟男声"},
        {"id": "ryan", "name": "Ryan", "gender": "male", "description": "年轻男声"},
        {"id": "aiden", "name": "Aiden", "gender": "male", "description": "磁性男声"},
        {"id": "ono_anna", "name": "Ono Anna", "gender": "female", "description": "甜美女声"},
        {"id": "sohee", "name": "Sohee", "gender": "female", "description": "韩语女声"},
    ]
    return {
        "success": True,
        "speakers": speakers,
        "total": len(speakers)
    }
