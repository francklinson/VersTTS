#!/usr/bin/env python3
"""
Seed-VC 路由（音声转换 Voice Conversion）
通过独立服务调用 Seed-VC v1（XLS-R 内容编码器，端口 8014）。

输入输出与 TTS 不同：无文本，输入是
  - source: 内容音频（要保留的话，谁说的都行）
  - target: 目标音色参考（说话人库选 speaker_id 或上传自定义参考）
输出 = 内容与 source 一致、音色为 target 说话人的转换音频。

单条转换统一走任务队列（/tasks/submit + 轮询）；本路由的同步 POST / 作为
兼容/直连入口，并提供音频上传端点 /upload-source 供前端落地源音频。
"""

import time
import asyncio
import os
from datetime import datetime
import requests
import soundfile as sf
from fastapi import APIRouter, Form, Request, HTTPException, UploadFile, File
from typing import Optional

from backend.logger_config import OperationLogger, system_logger
from backend.models import TTSResponse
from backend.services import get_speaker_by_id
from backend.core import audio_to_base64
from backend.core.audio_utils import build_meaningful_filename
from backend.config import OUTPUTS_DIR, SEEDVC_HOST, SEEDVC_PORT

router = APIRouter()

SEEDVC_SERVICE_URL = f"http://{SEEDVC_HOST}:{SEEDVC_PORT}/vc"
SEEDVC_HEALTH_URL = f"http://{SEEDVC_HOST}:{SEEDVC_PORT}/health"


def _check_seedvc_service():
    """检查 Seed-VC 独立服务是否运行"""
    try:
        response = requests.get(SEEDVC_HEALTH_URL, timeout=3)
        return response.status_code == 200
    except Exception:
        return False


@router.post("/upload-source")
async def upload_source(file: UploadFile = File(...)):
    """上传内容音频（要转换的源音频），落地到 uploads/ 并返回服务端路径。

    前端先调用本端点拿到 path，再随 /tasks/submit 传入 source_audio 字段。
    """
    try:
        ext = os.path.splitext(file.filename or "source.wav")[1] or ".wav"
        os.makedirs("uploads", exist_ok=True)
        save_path = f"uploads/seedvc_source_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
        data = await file.read()
        with open(save_path, "wb") as f:
            f.write(data)
        system_logger.info(f"【Seed-VC】源音频已上传: {save_path} ({len(data)} bytes)")
        return {"success": True, "path": save_path}
    except Exception as e:
        system_logger.error(f"【Seed-VC】上传源音频失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/upload-target")
async def upload_target(file: UploadFile = File(...)):
    """上传自定义目标音色参考音频，落地到 uploads/ 并返回服务端路径。

    不选说话人库 speaker_id 时，前端可用本端点上传任意参考音色。
    """
    try:
        ext = os.path.splitext(file.filename or "target.wav")[1] or ".wav"
        os.makedirs("uploads", exist_ok=True)
        save_path = f"uploads/seedvc_target_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
        data = await file.read()
        with open(save_path, "wb") as f:
            f.write(data)
        system_logger.info(f"【Seed-VC】目标参考音频已上传: {save_path} ({len(data)} bytes)")
        return {"success": True, "path": save_path}
    except Exception as e:
        system_logger.error(f"【Seed-VC】上传目标参考音频失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/")
async def voice_convert(
        request: Request,
        source_audio: str = Form(..., description="内容音频路径"),
        speaker_id: Optional[str] = Form(None, description="目标说话人ID（说话人库）"),
        target_audio: Optional[str] = Form(None, description="自定义目标参考音频路径"),
        diffusion_steps: int = Form(30),
        length_adjust: float = Form(1.0),
        inference_cfg_rate: float = Form(0.7),
        output_format: str = Form("url"),
):
    """Seed-VC 音声转换 —— 通过独立服务（同步直连入口）"""
    start_time = time.time()
    client_ip = request.client.host if request.client else "unknown"
    _cleanup_paths = []  # 临时文件清理清单

    try:
        request_params = {
            "source_audio": source_audio, "speaker_id": speaker_id,
            "target_audio": target_audio, "diffusion_steps": diffusion_steps,
            "length_adjust": length_adjust, "inference_cfg_rate": inference_cfg_rate,
        }
        OperationLogger.log_api_request("/tts/seedvc", "POST", request_params, client_ip)
        system_logger.info(f"【Seed-VC】请求 | source: {source_audio} | speaker: {speaker_id} | "
                           f"steps={diffusion_steps} cfg={inference_cfg_rate}")

        if not await asyncio.to_thread(_check_seedvc_service):
            raise HTTPException(
                status_code=503,
                detail="Seed-VC 独立服务未运行。请执行: ./start_server.sh start-seedvc"
            )

        if not source_audio or not os.path.exists(source_audio):
            raise HTTPException(status_code=400, detail=f"内容音频不存在: {source_audio}")

        # ---- 解析目标音色参考 ----
        speaker = None
        tgt_path = None
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if not speaker:
                raise HTTPException(status_code=404, detail=f"说话人不存在: {speaker_id}")
            tgt_path = speaker.get("audio_path")
            if not tgt_path or not os.path.exists(tgt_path):
                raise HTTPException(status_code=404, detail=f"说话人参考音频不存在: {tgt_path}")
        elif target_audio:
            if not os.path.exists(target_audio):
                raise HTTPException(status_code=400, detail=f"目标参考音频不存在: {target_audio}")
            tgt_path = target_audio
        else:
            raise HTTPException(status_code=400, detail="需要 speaker_id 或 target_audio 指定目标音色")

        # ---- 调用独立服务 ----
        data = {
            "source_audio": source_audio,
            "target_audio": tgt_path,
            "diffusion_steps": diffusion_steps,
            "length_adjust": length_adjust,
            "inference_cfg_rate": inference_cfg_rate,
        }
        system_logger.info(f"【Seed-VC】调用独立服务: {SEEDVC_SERVICE_URL}")
        service_start = time.time()
        # 首次含懒加载可能较慢，放宽超时
        response = await asyncio.to_thread(requests.post, SEEDVC_SERVICE_URL, data=data, timeout=300)
        service_duration = time.time() - service_start
        system_logger.info(f"【Seed-VC】独立服务响应 | 状态码: {response.status_code} | "
                           f"耗时: {service_duration:.2f}s")

        if response.status_code != 200:
            # 评审 2567603 #218：错误体可能非 JSON（网关 502/504 的 HTML 页）
            try:
                error_detail = response.json().get("detail", "未知错误")
            except ValueError:
                error_detail = f"服务返回非 JSON 错误体（HTTP {response.status_code}）"
            raise HTTPException(status_code=response.status_code, detail=error_detail)

        result = response.json()
        if not result.get("success"):
            raise HTTPException(status_code=500, detail="Seed-VC 转换失败")

        audio_path = result.get("audio_path")
        sample_rate = result.get("sample_rate", 22050)
        if not audio_path or not os.path.exists(audio_path):
            raise HTTPException(status_code=500, detail=f"音频文件未生成: {audio_path}")

        # 保存到 outputs（统一命名；源文件名做摘要）
        _spk_name = speaker.get("name") if speaker else None
        _src_base = os.path.splitext(os.path.basename(source_audio))[0]
        _text_digest = _src_base[:30]  # 复用 text 摘要位承载源音频名
        _filename = build_meaningful_filename("seedvc", "convert", _text_digest,
                                              speaker_name=_spk_name)
        output_path = os.path.join(OUTPUTS_DIR, _filename)
        audio_data, sr = sf.read(audio_path)
        sf.write(output_path, audio_data, samplerate=sr)

        # 清理服务端临时文件
        try:
            os.remove(audio_path)
        except Exception:
            pass
        _cleanup_paths.clear()

        total_duration = time.time() - start_time
        OperationLogger.log_tts_request("Seed-VC", _src_base, {
            "service_duration": round(service_duration, 3),
            "total_duration": round(total_duration, 3),
        }, total_duration, "成功")
        system_logger.info(f"【Seed-VC】完成 | 总耗时: {total_duration:.2f}s | 输出: {output_path}")

        if output_format == "base64":
            return TTSResponse(success=True, message="转换成功",
                               audio_base64=audio_to_base64(output_path),
                               sample_rate=sample_rate)
        return TTSResponse(success=True, message="转换成功",
                           audio_url=f"/audio/{os.path.basename(output_path)}",
                           sample_rate=sample_rate)

    except HTTPException:
        raise
    except Exception as e:
        total_duration = time.time() - start_time
        OperationLogger.log_error("Seed-VC转换错误", str(e))
        OperationLogger.log_tts_request("Seed-VC", source_audio, {}, total_duration, f"失败: {str(e)}")
        system_logger.error(f"【Seed-VC】错误: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        for p in _cleanup_paths:
            try:
                os.remove(p)
            except Exception:
                pass
