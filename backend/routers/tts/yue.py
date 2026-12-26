#!/usr/bin/env python3
"""YuE2 路由（歌词→完整歌曲 Song Generation）
通过独立服务调用 YuE2（AR-NAR MoT + 流匹配 + VAE，端口 8019，输出 48kHz 立体声）。

输入输出与 TTS/VC 均不同：输入是歌词 + 风格描述（无参考音频），
输出是一首带人声和伴奏的完整歌曲（48kHz FLAC），无逐句对照文本，
不做内容校验（verify_and_cleanup）。

单条生成统一走任务队列（/tasks/submit + 轮询）；本路由的同步 POST /generate
作为兼容/直连入口。
"""

import asyncio
from typing import Optional
import os
import time
from datetime import datetime
import requests
from fastapi import APIRouter, Form, HTTPException

from backend.logger_config import system_logger
from backend.config import YUE_HOST, YUE_PORT, OUTPUTS_DIR

router = APIRouter()

YUE_SERVICE_URL = f"http://{YUE_HOST}:{YUE_PORT}/generate"
YUE_HEALTH_URL = f"http://{YUE_HOST}:{YUE_PORT}/health"


def _check_yue_service():
    """检查 YuE 独立服务是否运行"""
    try:
        response = requests.get(YUE_HEALTH_URL, timeout=3)
        return response.status_code == 200
    except Exception:
        return False


@router.post("/generate")
async def generate(
        style: str = Form(..., description="风格描述（语言/曲风/人声/乐器/BPM）"),
        lyrics: str = Form(..., description="歌词（支持 [Verse]/[Chorus] 段落标记）"),
        cot: str = Form("full", description="乐谱规划模式 full/melody/off"),
        seed: Optional[int] = Form(None, description="随机种子（复现用）"),
        abc: Optional[str] = Form(None, description="外部 ABC 乐谱（需 cot=full/melody）"),
):
    """同步直连生成入口（兼容/调试用；正式链路走 /tasks/submit 任务队列）。"""
    if not await asyncio.to_thread(_check_yue_service):
        raise HTTPException(
            status_code=503,
            detail="YuE 独立服务未启动，请执行: ./start_server.sh start-yue"
        )
    try:
        response = await asyncio.to_thread(requests.post,
            YUE_SERVICE_URL,
            data={
                "style": style, "lyrics": lyrics, "cot": cot,
                "seed": str(seed if seed is not None else ""),
                "abc": abc or "",
            },
            timeout=600,  # 首次懒加载 ~15s + 生成 30-60s（整首歌）
        )
        if response.status_code != 200:
            raise HTTPException(status_code=500, detail=response.text)
        result = response.json()
        if not result.get("success"):
            raise HTTPException(status_code=500, detail=result.get("detail", "生成失败"))
        return result
    except HTTPException:
        raise
    except requests.RequestException as e:
        raise HTTPException(status_code=503, detail=f"YuE 服务连接失败: {e}")
