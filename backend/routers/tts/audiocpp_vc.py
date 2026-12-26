#!/usr/bin/env python3
"""audio.cpp VC/MUSIC/SFX 引擎路由。

提供统一的音频上传端点供前端落地源音频/参考音频。
任务本身走全局任务队列（/tasks/submit → handle_audiocpp_task_run），
本模块只负责文件落地与引擎健康检查。
"""
import os
from datetime import datetime

from fastapi import APIRouter, File, UploadFile, HTTPException

from backend.logger_config import system_logger

router = APIRouter()

UPLOAD_DIR = "uploads"


@router.post("/upload-source")
async def upload_source(file: UploadFile = File(...)):
    """上传内容音频（VC 源音频 / 音乐参考），落地并返回服务端路径。"""
    try:
        ext = os.path.splitext(file.filename or "source.wav")[1] or ".wav"
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        save_path = os.path.join(
            UPLOAD_DIR,
            f"audiocpp_source_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}",
        )
        data = await file.read()
        with open(save_path, "wb") as f:
            f.write(data)
        # 必须返回绝对路径：audio.cpp 服务端按自己的 cwd 解析相对路径，
        # 主服务 cwd 与 audiocpp 部署目录不同 → 相对路径必然 404
        save_path = os.path.abspath(save_path)
        system_logger.info(f"【audio.cpp VC】源音频已上传: {save_path} ({len(data)} bytes)")
        return {"success": True, "path": save_path}
    except Exception as e:
        system_logger.error(f"【audio.cpp VC】上传源音频失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/health")
async def health():
    """audio.cpp 单服务健康检查（8390）。"""
    import requests
    from backend.config import AUDIOCPP_HOST, AUDIOCPP_PORT
    try:
        response = requests.get(f"http://{AUDIOCPP_HOST}:{AUDIOCPP_PORT}/health", timeout=3)
        return {"status": "healthy" if response.status_code == 200 else "unhealthy"}
    except Exception:
        return {"status": "unhealthy"}
