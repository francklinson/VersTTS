#!/usr/bin/env python3
"""AuK 路由（腾讯混元语音生成+编辑基础模型）
通过独立服务调用 AuK（端口 8018，输出 24kHz）。18 种任务模式：
生成（零样本克隆/音色描述合成）+ 编辑（内容/声学/副语言）+ 增强/分离。

单条任务统一走任务队列（/tasks/submit + 轮询）；本路由提供音频上传端点
/upload-audio 供前端落地源/参考音频，以及同步 POST /generate 直连入口。
"""

import asyncio
import os
from datetime import datetime
import requests
from fastapi import APIRouter, Form, HTTPException, UploadFile, File

from backend.logger_config import system_logger
from backend.config import AUK_HOST, AUK_PORT, OUTPUTS_DIR

router = APIRouter()

AUK_SERVICE_URL = f"http://{AUK_HOST}:{AUK_PORT}/generate"
AUK_HEALTH_URL = f"http://{AUK_HOST}:{AUK_PORT}/health"


def _check_auk_service():
    """检查 AuK 独立服务是否运行"""
    try:
        response = requests.get(AUK_HEALTH_URL, timeout=3)
        return response.status_code == 200
    except Exception:
        return False


@router.post("/upload-audio")
async def upload_audio(file: UploadFile = File(...)):
    """上传源/参考音频，落地到 uploads/ 并返回服务端路径。

    前端先调用本端点拿到 path，再随 /tasks/submit 传入 source_audio/ref_audio 字段。
    """
    try:
        ext = os.path.splitext(file.filename or "audio.wav")[1] or ".wav"
        os.makedirs("uploads", exist_ok=True)
        save_path = f"uploads/auk_audio_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
        data = await file.read()
        with open(save_path, "wb") as f:
            f.write(data)
        system_logger.info(f"【AuK】音频已上传: {save_path} ({len(data)} bytes)")
        return {"success": True, "path": save_path}
    except Exception as e:
        system_logger.error(f"【AuK】上传音频失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/generate")
async def generate(
        mode: str = Form(...),
        instruction_params: str = Form("{}"),
        audio: str = Form(None),
        gen_seconds: float = Form(None),
        seed: int = Form(None),
        model_variant: str = Form("flash"),
):
    """同步直连生成入口（兼容/调试用；正式链路走 /tasks/submit 任务队列）。"""
    if not await asyncio.to_thread(_check_auk_service):
        raise HTTPException(
            status_code=503,
            detail="AuK 独立服务未启动，请执行: ./start_server.sh start-auk"
        )
    try:
        response = await asyncio.to_thread(requests.post,
            AUK_SERVICE_URL,
            data={
                "mode": mode,
                "instruction_params": instruction_params,
                "audio": audio or "",
                "gen_seconds": str(gen_seconds or ""),
                "seed": str(seed if seed is not None else ""),
                "model_variant": model_variant,
            },
            timeout=600,  # 首次懒加载 ~20s + Base 推理可达 60s+
        )
        if response.status_code != 200:
            # 子服务可能返回 HTML 错误页，统一转成 JSON 错误体（评审意见）
            try:
                detail = response.json().get("detail") or f"AuK 服务返回 {response.status_code}"
            except ValueError:
                detail = f"AuK 服务返回 {response.status_code}"
            raise HTTPException(status_code=500, detail=detail)
        result = response.json()
        if not result.get("success"):
            raise HTTPException(status_code=500, detail=result.get("detail", "生成失败"))
        return result
    except HTTPException:
        raise
    except requests.RequestException as e:
        raise HTTPException(status_code=503, detail=f"AuK 服务连接失败: {e}")
