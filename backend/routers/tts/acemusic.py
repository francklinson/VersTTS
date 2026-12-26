#!/usr/bin/env python3
"""ACE-Music 路由（歌词→完整歌曲 Song Generation）

ACE-Music V1 Flash（TimeDomain）：caption（结构化风格描述）+ 歌词 →
48kHz 24bit 立体声完整歌曲（vLLM looped LM + DiT + 解码器，supervisor 8326，
serve 本体 8327）。与 YuE 同为"歌词→整曲"引擎但榜位更高、速度快数倍。

输入输出与 TTS/VC 均不同：输入是结构化 caption + 带段落标记歌词（无参考音频），
输出是整首歌曲，无逐句对照文本，不做内容校验（verify_and_cleanup）。

caption 写法对质量影响极大（实测）：须分行逐项描述——曲风+人声 / 速度+情绪 /
前奏乐器 / 主歌进乐器 / 副歌配器 / 鼓组；歌词段落标记须带配器注释
（[Chorus - Full Band, Soaring Vocals]）。前端 AcemusicView 有结构化模板引导。

单条生成统一走任务队列（/tasks/submit + 轮询）；本路由的同步 POST /generate
作为兼容/直连入口。
"""

import asyncio
import os
from fastapi import APIRouter, Form, HTTPException

import requests

from backend.logger_config import system_logger
from backend.config import (
    ACEMUSIC_HOST, ACEMUSIC_SUPERVISOR_PORT, OUTPUTS_DIR,
)

router = APIRouter()

ACEMUSIC_SERVICE_URL = f"http://{ACEMUSIC_HOST}:{ACEMUSIC_SUPERVISOR_PORT}/generate"
ACEMUSIC_HEALTH_URL = f"http://{ACEMUSIC_HOST}:{ACEMUSIC_SUPERVISOR_PORT}/health"


def _check_acemusic_service():
    """检查 ACE-Music supervisor 是否运行（serve 本体由其懒加载）"""
    try:
        response = requests.get(ACEMUSIC_HEALTH_URL, timeout=3)
        return response.status_code == 200
    except Exception:
        return False


@router.post("/generate")
async def generate(
        caption: str = Form(..., description="风格描述（分行：曲风+人声/速度+情绪/前奏乐器/主歌进乐器/副歌配器/鼓组）"),
        lyrics: str = Form(..., description="歌词（段落标记带配器注释，如 [Chorus - Full Band, Soaring Vocals]）"),
        duration: float = Form(60, description="目标时长秒（0.08–600）"),
        seed: int = Form(None, description="随机种子（复现用）"),
        abc: bool = Form(True, description="先写 ABC 乐谱再生成（质量更稳）"),
):
    """同步直连生成入口（兼容/调试用；正式链路走 /tasks/submit 任务队列）。"""
    if not await asyncio.to_thread(_check_acemusic_service):
        raise HTTPException(
            status_code=503,
            detail="ACE-Music 监管服务未启动，请执行: ./start_server.sh start-acemusic"
        )
    try:
        response = await asyncio.to_thread(
            requests.post,
            ACEMUSIC_SERVICE_URL,
            json={
                "caption": caption,
                "lyrics": lyrics,
                "duration": duration,
                "seed": seed,
                "abc": abc,
            },
            # 时长按需放宽：supervisor 内部按 duration*4+600 兜底，这里取上限
            timeout=600 * 4 + 600,
        )
        if response.status_code != 200:
            raise HTTPException(status_code=response.status_code,
                                detail=f"ACE-Music 服务错误: {response.text[:300]}")
        result = response.json()
        if not result.get("success"):
            raise HTTPException(status_code=500,
                                detail=result.get("message") or "ACE-Music 生成失败")
        return result
    except HTTPException:
        raise
    except Exception as e:
        system_logger.error(f"【ACE-Music路由】生成失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))
